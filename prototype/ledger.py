"""Prototype: cross-region double-entry money ledger (stdlib only).

Core logic from OPTION4-money-ledger.md:
- Append-only balanced entries (sum zero per tx, per currency), integer minor units
- Idempotency keys: retry returns original, different payload = conflict
- Per-account locks acquired in sorted order (deadlock-free), balance check inside lock
- Home-region writer per account; remote region must forward (simulated)
- Hash-chained entries (tamper evidence), reconciliation, balance rebuild
- Holds/reservations, compensating reversal, FX via clearing accounts
Single-process teaching prototype: locks stand in for DB row locks / Raft shard.
"""
from __future__ import annotations
import hashlib, json, threading
from contextlib import contextmanager
from dataclasses import dataclass

class LedgerError(Exception): pass
class InsufficientFunds(LedgerError): pass
class IdempotencyConflict(LedgerError): pass
class WrongRegion(LedgerError): pass
class UnknownAccount(LedgerError): pass

@dataclass(frozen=True)
class Entry:
    seq: int; tx_id: str; account_id: str; amount: int; currency: str
    prev_hash: str; entry_hash: str; kind: str = "transfer"

@dataclass(frozen=True)
class Receipt:
    tx_id: str; idempotency_key: str; entries: tuple; duplicate: bool = False

def _valid_amount(a):
    return isinstance(a, int) and not isinstance(a, bool) and a > 0

class Ledger:
    def __init__(self, region="in-west"):
        self.region = region
        self._accounts = {}          # id -> {currency, home_region, allow_negative}
        self._balances = {}          # id -> int (cache, rebuildable)
        self._holds = {}             # hold_id -> {account, amount, state}
        self._entries = []
        self._idem = {}              # key -> (fingerprint, Receipt)
        self._locks = {}
        self._meta = threading.Lock()
        self._tx_lock = threading.RLock()  # serialises idem-check+append+chain across disjoint account pairs
        self._reversed = set()             # tx_ids already reversed (any key)
        self._seq = 0
        self._last_hash = "GENESIS"

    def open_account(self, account_id, currency="INR", home_region=None, allow_negative=False):
        if not isinstance(account_id, str) or not account_id: raise ValueError("account_id")
        if not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha(): raise ValueError("currency")
        with self._meta:
            if account_id in self._accounts: raise LedgerError("account exists")
            self._accounts[account_id] = {"currency": currency.upper(),
                "home_region": home_region or self.region, "allow_negative": allow_negative}
            self._balances[account_id] = 0
            self._locks[account_id] = threading.Lock()

    def _lock_accounts(self, ids):
        # Deterministic sorted order => no lock-ordering deadlock (tested A->B vs B->A).
        locks = [self._locks[i] for i in sorted(set(ids))]
        for l in locks: l.acquire()
        return locks

    @staticmethod
    def _unlock(locks):
        for l in reversed(locks): l.release()

    @contextmanager
    def _tx_locked(self, ids):
        # Account locks alone don't protect _seq/_last_hash/_idem when two
        # transfers touch disjoint pairs; _tx_lock makes check+append atomic.
        with self._tx_lock:
            locks = self._lock_accounts(ids)
            try: yield
            finally: self._unlock(locks)

    def _ensure_clearing(self, account_id, currency):
        try: self.open_account(account_id, currency, allow_negative=True)
        except LedgerError: pass  # created concurrently / already exists

    def _require(self, account_id):
        if account_id not in self._accounts: raise UnknownAccount(account_id)

    def _append_locked(self, tx_id, legs, kind):
        # legs: [(account, signed_amount, currency)]; must balance per currency.
        totals = {}
        for _, amt, cur in legs: totals[cur] = totals.get(cur, 0) + amt
        if any(v != 0 for v in totals.values()): raise LedgerError("unbalanced")
        out = []
        for acct, amt, cur in legs:
            self._seq += 1
            payload = json.dumps([self._seq, tx_id, acct, amt, cur, kind, self._last_hash], separators=(",",":"))
            h = hashlib.sha256(payload.encode()).hexdigest()
            e = Entry(self._seq, tx_id, acct, amt, cur, self._last_hash, h, kind)
            self._entries.append(e); self._last_hash = h
            self._balances[acct] += amt; out.append(e)
        return tuple(out)

    def _check_home(self, ids, via_region):
        via = via_region or self.region
        for i in ids:
            if self._accounts[i]["home_region"] != via:
                raise WrongRegion(f"{i} home={self._accounts[i]['home_region']} via={via}; forward to home region")

    def transfer(self, src, dst, amount, idempotency_key, currency=None, via_region=None, kind="transfer"):
        if not _valid_amount(amount): raise ValueError("amount must be positive int minor units")
        if src == dst: raise ValueError("self transfer")
        if not isinstance(idempotency_key, str) or not idempotency_key: raise ValueError("idempotency_key")
        for a in (src, dst):
            if a not in self._accounts: raise UnknownAccount(a)
        cur = (currency or self._accounts[src]["currency"]).upper()
        if self._accounts[src]["currency"] != cur or self._accounts[dst]["currency"] != cur:
            raise LedgerError("currency mismatch; use fx_transfer")
        fp = (src, dst, amount, cur, kind)
        with self._tx_locked([src, dst]):
            if idempotency_key in self._idem:
                old_fp, receipt = self._idem[idempotency_key]
                if old_fp != fp: raise IdempotencyConflict(idempotency_key)
                return Receipt(receipt.tx_id, idempotency_key, receipt.entries, duplicate=True)
            self._check_home([src], via_region)  # debit authority = src home region
            held = sum(h["amount"] for h in self._holds.values() if h["account"]==src and h["state"]=="active")
            if not self._accounts[src]["allow_negative"] and self._balances[src] - held < amount:
                raise InsufficientFunds(src)
            tx_id = f"tx-{len(self._idem)+1}-{hashlib.sha256(idempotency_key.encode()).hexdigest()[:12]}"
            entries = self._append_locked(tx_id, [(src,-amount,cur),(dst,amount,cur)], kind)
            receipt = Receipt(tx_id, idempotency_key, entries)
            self._idem[idempotency_key] = (fp, receipt)
            return receipt

    def fund(self, dst, amount, idempotency_key, clearing="__clearing__"):
        # External money in: clearing account (allow_negative) -> dst, still balanced.
        self._require(dst)
        if not _valid_amount(amount): raise ValueError("amount must be positive int minor units")
        if not isinstance(idempotency_key, str) or not idempotency_key: raise ValueError("idempotency_key")
        self._ensure_clearing(clearing, self._accounts[dst]["currency"])
        return self.transfer(clearing, dst, amount, idempotency_key, kind="funding")

    def reverse(self, receipt, idempotency_key):
        # Compensating entries, never delete/edit originals.
        legs = [(e.account_id, -e.amount, e.currency) for e in receipt.entries]
        ids = [a for a,_,_ in legs]
        for a in ids: self._require(a)
        with self._tx_locked(ids):
            if idempotency_key in self._idem:
                fp, r = self._idem[idempotency_key]
                if fp != ("reverse", receipt.tx_id): raise IdempotencyConflict(idempotency_key)
                return Receipt(r.tx_id, idempotency_key, r.entries, duplicate=True)
            if receipt.tx_id in self._reversed: raise LedgerError("already reversed")
            tx_id = f"rev-{receipt.tx_id}"
            entries = self._append_locked(tx_id, legs, "reversal")
            self._reversed.add(receipt.tx_id)
            r = Receipt(tx_id, idempotency_key, entries)
            self._idem[idempotency_key] = (("reverse", receipt.tx_id), r)
            return r

    def hold(self, account, amount, hold_id):
        if not _valid_amount(amount): raise ValueError("amount")
        self._require(account)
        locks = self._lock_accounts([account])
        try:
            if hold_id in self._holds: raise LedgerError("hold exists")
            held = sum(h["amount"] for h in self._holds.values() if h["account"]==account and h["state"]=="active")
            if self._balances[account] - held < amount: raise InsufficientFunds(account)
            self._holds[hold_id] = {"account": account, "amount": amount, "state": "active"}
        finally: self._unlock(locks)

    def release_hold(self, hold_id):
        h = self._holds.get(hold_id)
        if not h: raise LedgerError("hold not active")
        locks = self._lock_accounts([h["account"]])  # serialise vs spend/hold checks
        try:
            if h["state"] != "active": raise LedgerError("hold not active")
            h["state"] = "released"
        finally: self._unlock(locks)

    def balance(self, account):
        self._require(account); return self._balances[account]
    def available(self, account):
        self._require(account)
        held = sum(h["amount"] for h in self._holds.values() if h["account"]==account and h["state"]=="active")
        return self._balances[account] - held
    def entries(self): return tuple(self._entries)

    def verify_chain(self):
        prev = "GENESIS"
        for e in self._entries:
            if e.prev_hash != prev: return False
            payload = json.dumps([e.seq,e.tx_id,e.account_id,e.amount,e.currency,e.kind,e.prev_hash], separators=(",",":"))
            if hashlib.sha256(payload.encode()).hexdigest() != e.entry_hash: return False
            prev = e.entry_hash
        return prev == self._last_hash

    def reconcile(self):
        """Rebuild balances from entries; check per-currency sum zero. Returns (ok, rebuilt)."""
        rebuilt = {a: 0 for a in self._accounts}; per_cur = {}
        for e in self._entries:
            rebuilt[e.account_id] += e.amount
            per_cur[e.currency] = per_cur.get(e.currency,0) + e.amount
        ok = all(v==0 for v in per_cur.values()) and rebuilt == self._balances and self.verify_chain()
        return ok, rebuilt

    def fx_transfer(self, src, dst, src_amount, dst_amount, idempotency_key, rate_note=""):
        """FX as two balanced legs via per-currency clearing accounts; rate recorded in kind."""
        if not (_valid_amount(src_amount) and _valid_amount(dst_amount)): raise ValueError("amounts")
        self._require(src); self._require(dst)
        sc, dc = self._accounts[src]["currency"], self._accounts[dst]["currency"]
        if sc == dc: raise LedgerError("same currency; use transfer")
        for cur in (sc, dc):
            self._ensure_clearing(f"__fx_clearing_{cur}__", cur)
        fp = ("fx", src, dst, src_amount, dst_amount, rate_note)
        with self._tx_locked([src, dst, f"__fx_clearing_{sc}__", f"__fx_clearing_{dc}__"]):
            if idempotency_key in self._idem:
                old, r = self._idem[idempotency_key]
                if old != fp: raise IdempotencyConflict(idempotency_key)
                return Receipt(r.tx_id, idempotency_key, r.entries, duplicate=True)
            held = sum(h["amount"] for h in self._holds.values() if h["account"]==src and h["state"]=="active")
            if not self._accounts[src]["allow_negative"] and self._balances[src] - held < src_amount:
                raise InsufficientFunds(src)
            tx_id = f"fx-{hashlib.sha256(idempotency_key.encode()).hexdigest()[:12]}"
            entries = self._append_locked(tx_id, [
                (src,-src_amount,sc),(f"__fx_clearing_{sc}__",src_amount,sc),
                (f"__fx_clearing_{dc}__",-dst_amount,dc),(dst,dst_amount,dc)], f"fx:{rate_note}")
            r = Receipt(tx_id, idempotency_key, entries)
            self._idem[idempotency_key] = (fp, r); return r

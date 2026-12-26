"""Prototype: cross-region double-entry money ledger (stdlib only).

Core logic from OPTION4-money-ledger.md:
- Append-only balanced entries (sum zero per tx, per currency), integer minor units
- Idempotency keys scoped per client: retry returns original, different
  payload = conflict; failed attempts never consume a key
- Per-account locks acquired in sorted order (deadlock-free), balance and
  hold checks inside the lock; a tx lock serialises idempotency-check +
  append + hash-chain across disjoint account pairs
- Home-region writer per account; remote region must forward (simulated)
- Hash-chained entries (optionally HMAC-keyed), reconciliation, balance rebuild
- Holds/reservations with expiry + capture, compensating reversal that is
  verified against the stored transaction (a forged receipt cannot mint
  money) and cannot overdraw, FX via clearing accounts, atomic fees,
  largest-remainder splits (rounding never creates or loses a minor unit)
- Fraud controls: reserved system accounts, amount/identifier caps,
  exact-type validation (int/str subclasses with lying dunders cannot
  reverse a transfer's direction or impersonate an account), account
  freeze (debits blocked, credits land), bounded audit log of
  rejected attempts, per-account statement index with prefix balances,
  reconciliation over derived state too (idempotency fingerprints
  must describe their tx's legs, reversal legs must negate the
  original, captured holds are bound to their capture, prefix
  balances never overdrew, locks/audit/clock/containers unaliased);
  FX destination may not be its own clearing (net-zero burn).
  Every state mutation (including hold/release/expiry/freeze) is
  serialised by the tx lock, so reconcile never observes a
  half-applied hold/audit update and false-alarms tamper

DSA notes (all hot paths avoid scans over unrelated data):
- idempotency / tx index / balances / held totals: hash maps, O(1)
- hold expiry: min-heap by expiry, lazy deletion, O(log n) insert
- statement pages + balance-at-seq: per-account sorted seq list + prefix
  sums, bisect O(log n) seek
- audit log: bounded deque (ring), O(1) append, capped memory
- split rounding: largest remainder, O(n log n)

Single-process teaching prototype: locks stand in for DB row locks / Raft
shard, and the caller is trusted -- production AuthN/Z (who may debit
which account) lives in the API layer in front of this core; see the
design doc, section 9. Amounts are capped at MAX_AMOUNT minor units so a
value always fits a signed 64-bit DB column with headroom.
"""
from __future__ import annotations

import bisect
import hashlib
import heapq
import hmac
import json
import math
import re
import threading
import time
import unicodedata
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass

MAX_AMOUNT = 10 ** 18
MAX_BALANCE = 9 * 10 ** 18
MAX_ID_LEN = 256
MAX_KEY_LEN = 512
MAX_RATE_PART = 10 ** 12
AUDIT_CAP = 10_000
_LOCK_TYPE = type(threading.Lock())
_LOCAL_TYPE = type(threading.local())
_RLOCK_TYPE = type(threading.RLock())
_AUDIT_EVENTS = frozenset({
    "account_frozen", "account_unfrozen", "wrong_region",
    "system_account_as_source", "frozen_debit_blocked",
    "insufficient_funds", "idempotency_conflict", "forged_receipt",
    "double_reversal", "fx_clearing_as_destination"})
_TX_ID = re.compile(r"\A(tx|fx)-([0-9]+)-([0-9a-f]{16})\Z")
PUBLIC_KINDS = frozenset(
    {"transfer", "payout", "fee", "refund", "settlement", "chargeback"})
# \A/\Z, not ^/$: "$" also matches before a trailing newline, which let
# "INR\n" pass as a currency and "__clr__\n" as a reserved account name.
_RESERVED = re.compile(r"\A__[A-Za-z0-9_]+__\Z")
_CURRENCY = re.compile(r"\A[A-Za-z]{3}\Z")
# Canonical clearing names encode their currency; creating one for a
# different currency permanently poisons that currency's funding/FX
# (the name then exists with the wrong currency and can never be
# re-opened). fund() must reject such a custom clearing name.
# Case-insensitive pattern for *detection*: "__CLEARING_INR__" /
# "__clearing_inr__" are not the canonical name, but creating them as
# separate system accounts fragmented the clearing pool across
# lookalike names while reconcile reported ok.
_CANONICAL_CI = re.compile(r"\A__(fx_)?clearing_([A-Za-z]{3})__\Z",
                           re.IGNORECASE)


class LedgerError(Exception):
    pass


class InsufficientFunds(LedgerError):
    pass


class IdempotencyConflict(LedgerError):
    pass


class WrongRegion(LedgerError):
    pass


class UnknownAccount(LedgerError):
    pass


class AccountFrozen(LedgerError):
    pass


@dataclass(frozen=True)
class Entry:
    seq: int
    tx_id: str
    account_id: str
    amount: int
    currency: str
    prev_hash: str
    entry_hash: str
    kind: str = "transfer"


@dataclass(frozen=True)
class Receipt:
    tx_id: str
    idempotency_key: str
    entries: tuple
    duplicate: bool = False


def _valid_amount(a):
    # Exact int, not a subclass: an int subclass with lying comparison
    # dunders passed isinstance/range checks with a negative actual
    # value, reversing the transfer direction (dst debited, bypassing
    # its frozen/held checks). bool is excluded by the exact check.
    return type(a) is int and 0 < a <= MAX_AMOUNT


def _valid_id(v, max_len=MAX_ID_LEN, allow_edge_space=False):
    # Exact str, not a subclass: a str subclass with lying __hash__/
    # __eq__ impersonated another account/client/hold in dict lookups
    # while its actual value was written into entries, and spoofed the
    # transfer-kind allowlist ("funding" hashing/equalling "transfer").
    # Reject C0/C1 controls, format chars (bidi overrides, zero-width),
    # lone surrogates (crash UTF-8 encoding in tx-id derivation) and
    # line/paragraph separators (log/statement spoofing); ordinary
    # unicode letters remain allowed. Require NFKC-normalised form:
    # an NFD twin ("cafe" + combining acute) is visually identical to
    # the NFC account yet a distinct dict key (impersonation), and
    # compatibility forms (fullwidth "__clearing_INR__", ligatures,
    # NBSP) fold to a different identifier than they display as.
    # Also reject unassigned (Cn) and private-use (Co) codepoints and
    # variation selectors / combining grapheme joiner: all render as
    # nothing (or an arbitrary glyph) in statements, so "alice" plus
    # one is a distinct account that displays as "alice". Edge spaces
    # are the same trick in ASCII; idempotency keys are exempt (they
    # are opaque client tokens, never displayed as identity).
    return (type(v) is str and 0 < len(v) <= max_len
            and unicodedata.is_normalized("NFKC", v)
            and (allow_edge_space or v == v.strip(" "))
            and all(ord(c) >= 32 and not 127 <= ord(c) <= 159
                    and unicodedata.category(c)
                    not in ("Cf", "Cs", "Zl", "Zp", "Cn", "Co")
                    and not 0xFE00 <= ord(c) <= 0xFE0F
                    and not 0xE0100 <= ord(c) <= 0xE01EF
                    and ord(c) != 0x034F
                    for c in v))


def _valid_account_id(v):
    # An account id is displayed identity: it must contain a letter or
    # digit (not be spaces/punctuation/a lone combining mark) and must
    # not start with a combining mark (which renders on whatever
    # precedes it in a statement/log line).
    return (_valid_id(v)
            and any(c.isalnum() for c in v)
            and not unicodedata.category(v[0]).startswith("M"))


def _finite_number(v):
    # Exact int/float only (subclass comparisons can lie in the expiry
    # heap / sweep). int is always finite (math.isfinite(10**400)
    # raises OverflowError converting to float); bool is not a time.
    if type(v) is int:
        return True
    return type(v) is float and math.isfinite(v)


def split_amount(total, weights):
    """Split `total` minor units by `weights`, largest-remainder method.

    Guarantees sum(parts) == total exactly: floors first, then leftover
    units go one each to largest fractional remainders (ties: lowest
    index, deterministic). No float anywhere.
    """
    if not (type(total) is int and 0 <= total <= MAX_AMOUNT):
        raise ValueError("total")
    if isinstance(weights, (str, bytes, dict)) or weights is None:
        raise ValueError("weights must be an iterable of non-negative ints")
    # Consume at most cap+1 items: list(weights) first materialised an
    # unbounded generator/range before the length check could reject
    # it, so the 10,000 cap did not bound memory/time at all.
    ws = []
    try:
        for w in weights:
            ws.append(w)
            if len(ws) > 10_000:
                raise ValueError(
                    "weights must be non-negative ints, not all zero")
    except TypeError:
        raise ValueError(
            "weights must be an iterable of non-negative ints") from None
    if (not ws
            or any(type(w) is not int or not 0 <= w <= MAX_AMOUNT
                   for w in ws)
            or sum(ws) == 0):
        raise ValueError("weights must be non-negative ints, not all zero")
    denom = sum(ws)
    parts = [total * w // denom for w in ws]
    leftover = total - sum(parts)
    order = sorted(range(len(ws)),
                   key=lambda i: (-(total * ws[i] % denom), i))
    for i in order[:leftover]:
        parts[i] += 1
    return parts


def bps_fee(amount, bps, rounding="floor"):
    """Fee in minor units for `bps` basis points of `amount`, exact ints.

    rounding: "floor" (default, never overcharge), "ceil", "half_even".
    The fee leg itself is what gets booked, so a balanced transaction
    never silently drops the remainder.
    """
    # Exact int check: the old `_valid_amount(a) and a != 0` form let
    # 0.0 and False through (0.0 == 0), returning a float fee.
    if type(amount) is not int or not 0 <= amount <= MAX_AMOUNT:
        raise ValueError("amount")
    if type(bps) is not int or not 0 <= bps <= 10_000:
        raise ValueError("bps 0..10000")
    if type(rounding) is not str:
        raise ValueError("rounding")
    q, r = divmod(amount * bps, 10_000)
    if rounding == "floor":
        return q
    if rounding == "ceil":
        return q + (1 if r else 0)
    if rounding == "half_even":
        if r > 5_000 or (r == 5_000 and q % 2 == 1):
            return q + 1
        return q
    raise ValueError("rounding")


class Ledger:
    def __init__(self, region="in-west", chain_key=None, clock=time.time):
        if not _valid_id(region, 64):
            raise ValueError("region")
        if chain_key is not None and not (type(chain_key) is bytes
                                          and len(chain_key) >= 16):
            raise ValueError("chain_key must be >=16 bytes or None")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self.region = region
        self._chain_key = chain_key
        self._clock = clock
        self._accounts = {}
        self._balances = {}
        self._holds = {}
        self._held_total = {}
        self._expiry_heap = []
        self._entries = []
        self._tx_index = {}
        self._by_account = {}
        self._prefix = {}
        self._idem = {}
        self._locks = {}
        self._meta = threading.Lock()
        self._tx_lock = threading.RLock()
        self._audit_lock = threading.Lock()
        self._audit = deque(maxlen=AUDIT_CAP)
        self._reversed = set()
        self._local = threading.local()
        self._seq = 0
        self._last_hash = "GENESIS"

    def _in_clock(self):
        local = getattr(self, "_local", None)
        return type(local) is _LOCAL_TYPE and bool(
            getattr(local, "in_clock", False))

    def _guard_not_in_clock(self):
        # A clock that re-enters the ledger (buggy/adversarial
        # callable) previously deadlocked capture (nested release
        # took an account lock the outer capture already held) and
        # mutated balances during a rejection's audit record (nested
        # transfer on disjoint accounts succeeded while the outer
        # transfer was being rejected). The clock is documented pure;
        # enforce it: nested public calls raise LedgerError inside
        # the clock, which the clock-call sites already treat as a
        # broken clock (fail closed / audit ts None), so the outer
        # operation's own outcome is preserved.
        if self._in_clock():
            raise LedgerError("clock must not re-enter the ledger")

    def _call_clock(self):
        local = getattr(self, "_local", None)
        if type(local) is not _LOCAL_TYPE:
            return self._clock()  # tampered state; reconcile reports it
        local.in_clock = True
        try:
            return self._clock()
        finally:
            local.in_clock = False

    def _record(self, event, detail=""):
        # Cap detail length: a forged receipt's tx_id is attacker-sized,
        # and the ring cap counts entries, not bytes.
        detail = str(detail)[:256]
        try:
            ts = self._call_clock()
        except Exception:
            ts = None  # audit is best-effort; never mask the real error
        # A broken clock returning a huge string/int was stored verbatim
        # per audit entry (ring caps entries, not bytes). Keep only a
        # plausible exact-type timestamp.
        if not ((type(ts) is int and abs(ts) <= 10 ** 18)
                or (type(ts) is float and math.isfinite(ts))):
            ts = None
        # Best-effort to the end: a tampered audit container (None, an
        # unbounded list, ...) previously masked the real rejection
        # (AccountFrozen/InsufficientFunds/...) with AttributeError,
        # or silently dropped the ring cap. Never mask, never grow.
        try:
            if type(self._audit_lock) is not _LOCK_TYPE:
                return
            with self._audit_lock:
                if type(self._audit) is deque \
                        and self._audit.maxlen == AUDIT_CAP:
                    # Audit timestamps never go backwards in append
                    # order: a backwards/broken clock previously
                    # backdated rejection records (2000, 1000, 500),
                    # and concurrent records could invert by the
                    # clock-call/audit-lock gap. Clamp to the last
                    # recorded ts; reconcile checks the invariant.
                    if ts is not None:
                        # Last non-None ts (broken-clock entries are
                        # None and must not reset the clamp). Scan
                        # cost is amortised: each None entry is
                        # scanned past by at most one later record.
                        for last, _ev, _dt in reversed(self._audit):
                            if type(last) is int \
                                    or type(last) is float:
                                if ts < last:
                                    ts = last
                                break
                    self._audit.append((ts, event, detail))
        except Exception:
            pass

    def audit_log(self):
        """Bounded ring of rejected/suspicious attempts (oldest dropped)."""
        self._guard_not_in_clock()
        try:
            if type(self._audit_lock) is not _LOCK_TYPE:
                return ()
            with self._audit_lock:
                if type(self._audit) is not deque \
                        or self._audit.maxlen != AUDIT_CAP:
                    return ()
                return tuple(self._audit)
        except Exception:
            return ()

    def open_account(self, account_id, currency="INR", home_region=None,
                     allow_negative=False):
        self._guard_not_in_clock()
        if not _valid_account_id(account_id):
            raise ValueError("account_id")
        if account_id.startswith("__"):
            # The whole "__" prefix is the system namespace: a user
            # account "__clearing_INR" (no trailing "__") or
            # "__clearing_INR__x" impersonates a clearing account in
            # statements while escaping the exact reserved pattern.
            raise ValueError("account_id is reserved for system accounts")
        self._open(account_id, currency, home_region, allow_negative,
                   system=False)

    def _open(self, account_id, currency, home_region, allow_negative, system):
        # Defence in depth: open_account validates, but the internal
        # clearing path must not create an over-cap account id either
        # (fund()'s custom clearing name previously bypassed
        # MAX_ID_LEN, creating state reconcile itself then flagged).
        if not _valid_account_id(account_id):
            raise ValueError("account_id")
        if system != bool(_RESERVED.match(account_id)) or (
                not system and account_id.startswith("__")):
            raise ValueError("account_id is reserved for system accounts")
        if type(currency) is not str or not _CURRENCY.match(currency):
            raise ValueError("currency must be a 3-letter code")
        if home_region is not None and not _valid_id(home_region, 64):
            raise ValueError("home_region")
        if type(allow_negative) is not bool:
            raise ValueError("allow_negative must be bool")
        # tx_lock + accounts-last: a concurrent transfer/balance/freeze
        # that can see the account in _accounts must already find its
        # lock/balance/indexes (previously _accounts was inserted first
        # and a racing caller hit KeyError on _locks), and reconcile
        # (tx_lock) must never observe a half-opened account and report
        # false tamper. Lock order tx -> meta; meta holders never take tx.
        with self._tx_lock, self._meta:
            if account_id in self._accounts:
                raise LedgerError("account exists")
            self._balances[account_id] = 0
            self._held_total[account_id] = 0
            self._by_account[account_id] = []
            self._prefix[account_id] = []
            self._locks[account_id] = threading.Lock()
            self._accounts[account_id] = {
                "currency": currency.upper(),
                "home_region": home_region or self.region,
                "allow_negative": allow_negative,
                "frozen": False, "system": system}

    def _ensure_clearing(self, account_id, currency):
        m = _CANONICAL_CI.match(account_id) \
            if type(account_id) is str else None
        if m and account_id not in (f"__clearing_{currency.upper()}__",
                                    f"__fx_clearing_{currency.upper()}__"):
            raise LedgerError(
                f"{account_id} is a lookalike of the "
                f"{m.group(2).upper()} clearing name; the canonical "
                f"spelling is required")
        with self._meta:
            acct = self._accounts.get(account_id)
        if acct is None:
            try:
                self._open(account_id, currency, None, True, system=True)
                return
            except LedgerError:
                pass
            with self._meta:
                acct = self._accounts.get(account_id)
        if (not acct["system"] or acct["currency"] != currency
                or not acct["allow_negative"]):
            raise LedgerError(
                f"{account_id} is not a {currency} clearing account")

    def freeze_account(self, account_id):
        """Block debits/holds (fraud response); credits still land."""
        self._guard_not_in_clock()
        self._require(account_id)
        # Tx lock as well as the account lock: freeze/audit mutation
        # must not interleave with reconcile's snapshot (false tamper
        # alarm) or with an in-flight FX/fund clearing creation (a
        # freeze landing mid-creation made the FX fail after creating
        # both clearing accounts as a side effect).
        with self._tx_lock:
            locks = self._lock_accounts([account_id])
            try:
                self._accounts[account_id]["frozen"] = True
            finally:
                self._unlock(locks)
            self._record("account_frozen", account_id)

    def unfreeze_account(self, account_id):
        self._guard_not_in_clock()
        self._require(account_id)
        with self._tx_lock:
            locks = self._lock_accounts([account_id])
            try:
                self._accounts[account_id]["frozen"] = False
            finally:
                self._unlock(locks)
            self._record("account_unfrozen", account_id)

    def _require(self, account_id):
        # Exact str: a str subclass with lying __hash__/__eq__ resolved
        # to another account in the dict while its own value was
        # written into the entry (impersonation + statement lie).
        if type(account_id) is not str or account_id not in self._accounts:
            raise UnknownAccount(account_id)

    def _lock_accounts(self, ids):
        locks = [self._locks[i] for i in sorted(set(ids))]
        for lock in locks:
            lock.acquire()
        return locks

    @staticmethod
    def _unlock(locks):
        for lock in reversed(locks):
            lock.release()

    @contextmanager
    def _tx_locked(self, ids):
        with self._tx_lock:
            locks = self._lock_accounts(ids)
            try:
                yield
            finally:
                self._unlock(locks)

    @staticmethod
    def _check_key(idempotency_key, client_id):
        if not _valid_id(idempotency_key, MAX_KEY_LEN,
                         allow_edge_space=True):
            raise ValueError("idempotency_key")
        if not _valid_id(client_id):
            raise ValueError("client_id")

    def _check_home(self, ids, via_region):
        if via_region is not None and not _valid_id(via_region, 64):
            raise ValueError("via_region")
        via = via_region or self.region
        for i in ids:
            if self._accounts[i]["home_region"] != via:
                self._record("wrong_region", i)
                raise WrongRegion(
                    f"{i} home={self._accounts[i]['home_region']} via={via}; "
                    "forward to home region")

    @staticmethod
    def _check_via(via_region):
        # Validate type even on idempotent replay, where the region
        # itself is (correctly) not re-checked against home.
        if via_region is not None and not _valid_id(via_region, 64):
            raise ValueError("via_region")

    def _check_not_system_source(self, account_id):
        """Reserved clearing/system accounts may be debited only by the
        privileged internal legs (funding, FX clearing, verified
        reversal) -- never named as the source of a caller transfer,
        fee transfer, FX, or hold. Without this, naming
        __clearing_INR__ as src minted money: clearing is
        allow_negative, so the debit always 'succeeded'."""
        if self._accounts[account_id]["system"]:
            self._record("system_account_as_source", account_id)
            raise LedgerError(
                f"{account_id} is a system account; cannot be a source")

    def _check_debitable(self, account_id, amount):
        acct = self._accounts[account_id]
        if acct["frozen"]:  # system accounts too: freeze is a kill switch
            self._record("frozen_debit_blocked", account_id)
            raise AccountFrozen(account_id)
        if (not acct["allow_negative"]
                and self._balances[account_id]
                - self._held_total[account_id] < amount):
            self._record("insufficient_funds", account_id)
            raise InsufficientFunds(account_id)

    def _idem_hit(self, client_id, key, fingerprint):
        hit = self._idem.get((client_id, key))
        if hit is None:
            return None
        old_fp, receipt = hit
        if old_fp != fingerprint:
            self._record("idempotency_conflict", key)
            raise IdempotencyConflict(key)
        return Receipt(receipt.tx_id, key, receipt.entries, duplicate=True)

    def _hash(self, payload):
        if self._chain_key is not None:
            return hmac.new(self._chain_key, payload.encode(),
                            hashlib.sha256).hexdigest()
        return hashlib.sha256(payload.encode()).hexdigest()

    def _append_locked(self, tx_id, legs, kind):
        """Append balanced legs atomically: validate + hash everything
        before mutating, so a bad leg never leaves a partial tx, a seq
        gap, or a half-updated balance cache. legs=[(acct,amt,cur)]"""
        if tx_id in self._tx_index:
            raise LedgerError(f"duplicate tx_id {tx_id}")
        totals, projected = {}, {}
        for acct, amt, cur in legs:
            self._require(acct)
            if type(amt) is not int or amt == 0 or abs(amt) > MAX_AMOUNT:
                raise LedgerError("bad leg amount")
            if self._accounts[acct]["currency"] != cur:
                raise LedgerError("leg currency does not match account")
            totals[cur] = totals.get(cur, 0) + amt
            projected[acct] = projected.get(acct, self._balances[acct]) + amt
        if any(v != 0 for v in totals.values()):
            raise LedgerError("unbalanced")
        for acct, bal in projected.items():
            if abs(bal) > MAX_BALANCE:
                raise LedgerError("balance overflow cap")
            if bal < 0 and not self._accounts[acct]["allow_negative"]:
                raise InsufficientFunds(acct)
        out, seq, prev = [], self._seq, self._last_hash
        for acct, amt, cur in legs:
            seq += 1
            payload = json.dumps([seq, tx_id, acct, amt, cur, kind, prev],
                                 separators=(",", ":"))
            h = self._hash(payload)
            out.append(Entry(seq, tx_id, acct, amt, cur, prev, h, kind))
            prev = h
        self._seq, self._last_hash = seq, prev
        self._entries.extend(out)
        self._tx_index[tx_id] = tuple(out)
        for e in out:
            self._balances[e.account_id] += e.amount
            self._by_account[e.account_id].append(e)
            self._prefix[e.account_id].append(self._balances[e.account_id])
        return tuple(out)

    def _new_tx_id(self, prefix, client_id, key):
        digest = hashlib.sha256(
            f"{client_id}\x00{key}".encode()).hexdigest()[:16]
        return f"{prefix}-{len(self._idem) + 1}-{digest}"

    @staticmethod
    def _reversal_tx_id(orig_tx_id):
        # First reversal keeps the readable rev-<orig> form. Reversing
        # a reversal must not grow the id by "rev-" every round: the
        # old form made stored tx_id bytes quadratic in chain length
        # (16.8 MB after 2,043 reversals), crossed reconcile's 8192
        # cap so legit state reported tamper, and then labelled the
        # legit receipt forged. A digest of the original is bounded
        # and deterministic; reconcile re-derives it from the
        # fingerprint, and _append_locked rejects any collision.
        if orig_tx_id.startswith(("tx-", "fx-")):
            return f"rev-{orig_tx_id}"
        digest = hashlib.sha256(orig_tx_id.encode()).hexdigest()[:32]
        return f"rev2-{digest}"

    def transfer(self, src, dst, amount, idempotency_key, currency=None,
                 via_region=None, kind="transfer", client_id="default"):
        self._guard_not_in_clock()
        if type(kind) is not str or kind not in PUBLIC_KINDS:
            raise ValueError(f"kind must be one of {sorted(PUBLIC_KINDS)}")
        return self._transfer(src, dst, amount, idempotency_key, currency,
                              via_region, kind, client_id)

    def _transfer(self, src, dst, amount, idempotency_key, currency,
                  via_region, kind, client_id, allow_system_src=False):
        if not _valid_amount(amount):
            raise ValueError(
                "amount must be positive int minor units <= MAX_AMOUNT")
        # Exact-str guard before ==: a non-str object with a lying /
        # raising __eq__ ran attacker code (and crashed with its own
        # exception) before _require could reject its type. Exact
        # strings keep the old self-transfer error precedence.
        if type(src) is str and type(dst) is str and src == dst:
            raise ValueError("self transfer")
        self._check_key(idempotency_key, client_id)
        self._check_via(via_region)
        for a in (src, dst):
            self._require(a)
        if not allow_system_src:
            self._check_not_system_source(src)
        if currency is not None and (type(currency) is not str
                                     or not _CURRENCY.match(currency)):
            raise LedgerError("currency mismatch; use fx_transfer")
        cur = (currency or self._accounts[src]["currency"]).upper()
        if (self._accounts[src]["currency"] != cur
                or self._accounts[dst]["currency"] != cur):
            raise LedgerError("currency mismatch; use fx_transfer")
        self._sweep_expired()
        fp = (src, dst, amount, cur, kind)
        with self._tx_locked([src, dst]):
            hit = self._idem_hit(client_id, idempotency_key, fp)
            if hit:
                return hit
            self._check_home([src], via_region)
            self._check_debitable(src, amount)
            tx_id = self._new_tx_id("tx", client_id, idempotency_key)
            entries = self._append_locked(
                tx_id, [(src, -amount, cur), (dst, amount, cur)], kind)
            receipt = Receipt(tx_id, idempotency_key, entries)
            self._idem[(client_id, idempotency_key)] = (fp, receipt)
            return receipt

    def transfer_with_fee(self, src, dst, amount, fee, fee_account,
                          idempotency_key, via_region=None,
                          client_id="default"):
        """Atomic 3-leg transfer: src -(amount+fee), dst +amount,
        fee_account +fee. Fee is an explicit leg, never silent rounding."""
        self._guard_not_in_clock()
        if not _valid_amount(amount):
            raise ValueError("amount")
        if not (type(fee) is int and 0 <= fee <= MAX_AMOUNT):
            raise ValueError("fee")
        if amount + fee > MAX_AMOUNT:
            raise ValueError("amount+fee exceeds cap")
        # Same exact-str guard as _transfer: `fee_account in (src, dst)`
        # invoked a non-str fee_account's reflected __eq__ pre-validation.
        if type(src) is str and type(dst) is str \
                and type(fee_account) is str \
                and (src == dst or fee_account in (src, dst)):
            raise ValueError("src/dst/fee_account must differ")
        self._check_key(idempotency_key, client_id)
        self._check_via(via_region)
        for a in (src, dst, fee_account):
            self._require(a)
        self._check_not_system_source(src)
        cur = self._accounts[src]["currency"]
        if any(self._accounts[a]["currency"] != cur
               for a in (dst, fee_account)):
            raise LedgerError("currency mismatch; use fx_transfer")
        self._sweep_expired()
        fp = ("fee_transfer", src, dst, amount, fee, fee_account, cur)
        with self._tx_locked([src, dst, fee_account]):
            hit = self._idem_hit(client_id, idempotency_key, fp)
            if hit:
                return hit
            self._check_home([src], via_region)
            self._check_debitable(src, amount + fee)
            legs = [(src, -(amount + fee), cur), (dst, amount, cur)]
            if fee:
                legs.append((fee_account, fee, cur))
            tx_id = self._new_tx_id("tx", client_id, idempotency_key)
            entries = self._append_locked(tx_id, legs, "transfer")
            receipt = Receipt(tx_id, idempotency_key, entries)
            self._idem[(client_id, idempotency_key)] = (fp, receipt)
            return receipt

    def fund(self, dst, amount, idempotency_key, clearing=None,
             client_id="default"):
        """External money in: per-currency clearing -> dst, balanced.
        `clearing` must be a reserved __name__ system account, so
        funding can never drain a user account named as the source."""
        self._guard_not_in_clock()
        self._require(dst)
        if self._accounts[dst]["system"]:
            raise LedgerError("cannot fund a system account")
        if not _valid_amount(amount):
            raise ValueError(
                "amount must be positive int minor units <= MAX_AMOUNT")
        self._check_key(idempotency_key, client_id)
        cur = self._accounts[dst]["currency"]
        # Explicit falsy clearing ("", [], 0) is a caller error, not a
        # request for the default: `clearing or default` silently
        # substituted a different source account than named.
        if clearing is None:
            clearing = f"__clearing_{cur}__"
        # Length cap before the regex: an unbounded reserved name
        # (e.g. "__" + 5,000 chars + "__") previously created a
        # system account past MAX_ID_LEN -- unbounded stored id in
        # every entry/hash payload, and reconcile() then reported
        # the legitimately-created state as tampered.
        if type(clearing) is not str or len(clearing) > MAX_ID_LEN \
                or not _RESERVED.match(clearing):
            raise ValueError(
                "clearing must be a reserved __name__ system account")
        if _CANONICAL_CI.match(clearing) \
                and clearing != f"__clearing_{cur}__":
            # Covers wrong-currency canonical names, case variants
            # (pool fragmentation) and the FX clearing pool (funding
            # must not drain/mix the FX pool; custom __name__
            # clearings remain available).
            raise ValueError(
                f"{clearing} is not the {cur} funding clearing name; "
                f"cannot fund a {cur} account from it")
        # Idempotency pre-check under tx_lock before creating the
        # clearing account: a replay/conflict must not create a new
        # system account as a side effect. _transfer re-checks inside.
        with self._tx_lock:
            hit = self._idem_hit(client_id, idempotency_key,
                                 (clearing, dst, amount, cur, "funding"))
            if hit:
                return hit
            # Overflow pre-check (balance stable under tx_lock: appends
            # need it) so a doomed fund does not create a brand-new
            # custom clearing account as a side effect.
            if self._balances[dst] + amount > MAX_BALANCE:
                raise LedgerError("balance overflow cap")
            self._ensure_clearing(clearing, cur)
            return self._transfer(clearing, dst, amount, idempotency_key,
                                  None, None, "funding", client_id,
                                  allow_system_src=True)

    def reverse(self, receipt, idempotency_key, client_id="default"):
        """Compensating entries; originals never edited/deleted.

        Receipt verified against stored tx (O(1) index): fabricated or
        altered receipts rejected, so reversal cannot mint/steal. The
        reversal must itself be funded: if the credited account spent
        the money, InsufficientFunds, consuming neither key nor the
        already-reversed mark (retry after top-up; production routes
        to suspense/collections rather than forcing a negative)."""
        self._guard_not_in_clock()
        self._check_key(idempotency_key, client_id)
        # Snapshot fields exactly once: a Receipt subclass property that
        # returned the real tx_id for verification and a different one
        # afterwards made _reversed/idempotency record the wrong tx, so
        # the honest receipt could be reversed a second time. A raising
        # property also leaked its exception instead of LedgerError.
        try:
            orig_tx_id = receipt.tx_id
            orig_entries = receipt.entries
        except Exception:
            orig_tx_id = orig_entries = None
        if not isinstance(receipt, Receipt) \
                or type(orig_tx_id) is not str \
                or not 0 < len(orig_tx_id) <= 8192 \
                or type(orig_entries) is not tuple \
                or not 1 <= len(orig_entries) <= 8:
            # Shape-cap before comparing: a real tx has <=4 legs, and an
            # attacker-sized tx_id/entries must not reach the audit log
            # or an unbounded equality scan. Legit tx_ids are bounded
            # (see _reversal_tx_id); 8192 is generous headroom.
            self._record("forged_receipt", repr(type(receipt)))
            raise LedgerError("unknown or forged receipt")
        # Exact Entry/field types before equality: an Entry subclass
        # (or an int/str subclass field) with __eq__ returning True
        # made a fabricated entries tuple compare equal to the stored
        # tx. Legs are built from stored entries, so this could not
        # mint -- but "verified against stored tx" must mean verified.
        if any(type(e) is not Entry
               or type(e.seq) is not int
               or type(e.tx_id) is not str or len(e.tx_id) > 8192
               or type(e.account_id) is not str
               or len(e.account_id) > MAX_ID_LEN
               or type(e.amount) is not int
               or type(e.currency) is not str or len(e.currency) > 3
               or type(e.prev_hash) is not str or len(e.prev_hash) > 64
               or type(e.entry_hash) is not str
               or len(e.entry_hash) > 64
               or type(e.kind) is not str or len(e.kind) > 128
               for e in orig_entries):
            self._record("forged_receipt", orig_tx_id)
            raise LedgerError("unknown or forged receipt")
        stored = self._tx_index.get(orig_tx_id)
        if stored is None or orig_entries != stored:
            self._record("forged_receipt", orig_tx_id)
            raise LedgerError("unknown or forged receipt")
        legs = [(e.account_id, -e.amount, e.currency) for e in stored]
        ids = [a for a, _, _ in legs]
        self._sweep_expired()
        with self._tx_locked(ids):
            hit = self._idem_hit(client_id, idempotency_key,
                                 ("reverse", orig_tx_id))
            if hit:
                return hit
            if orig_tx_id in self._reversed:
                self._record("double_reversal", orig_tx_id)
                raise LedgerError("already reversed")
            net_debit = {}
            for acct, amt, _ in legs:
                if amt < 0:
                    net_debit[acct] = net_debit.get(acct, 0) - amt
            for acct, debit in net_debit.items():
                self._check_debitable(acct, debit)
            tx_id = self._reversal_tx_id(orig_tx_id)
            entries = self._append_locked(tx_id, legs, "reversal")
            self._reversed.add(orig_tx_id)
            r = Receipt(tx_id, idempotency_key, entries)
            self._idem[(client_id, idempotency_key)] = (
                ("reverse", orig_tx_id), r)
            return r

    def _sweep_expired(self):
        """Expire due holds: heap O(log n), stale entries skipped lazily.
        Callers hold no account/meta lock (fund holds only the tx
        RLock, which re-enters); the expiry mutation itself runs
        under the tx lock so reconcile can never observe the heap
        popped but the hold still active / held_total not yet freed
        and false-alarm tamper. Lock order tx -> account -> meta,
        except the heap pop (tx -> meta, released before accounts)."""
        if not self._expiry_heap:
            return  # fast path: no expiring holds (benign race, next call sweeps)
        try:
            now = self._call_clock()
        except Exception:
            return  # raising clock = broken clock (below), not a crash
            # of every sweep-touching op with the clock's exception
        if not _finite_number(now):
            return  # broken clock: fail closed, holds stay reserved;
            # capture re-checks the clock and raises explicitly
        with self._tx_lock:
            due = []
            with self._meta:
                while self._expiry_heap \
                        and self._expiry_heap[0][0] <= now:
                    due.append(heapq.heappop(self._expiry_heap)[1])
            for hold_id in due:
                h = self._holds.get(hold_id)
                if h is None:
                    continue
                locks = self._lock_accounts([h["account"]])
                try:
                    if h["state"] == "active" \
                            and h["expires_at"] is not None \
                            and h["expires_at"] <= now:
                        h["state"] = "expired"
                        self._held_total[h["account"]] -= h["amount"]
                finally:
                    self._unlock(locks)

    def hold(self, account, amount, hold_id, expires_at=None,
             via_region=None):
        self._guard_not_in_clock()
        if not _valid_amount(amount):
            raise ValueError("amount")
        if not _valid_id(hold_id):
            raise ValueError("hold_id")
        if expires_at is not None and not _finite_number(expires_at):
            raise ValueError("expires_at must be a finite timestamp")
        self._check_via(via_region)
        self._require(account)
        self._check_not_system_source(account)
        if expires_at is not None:
            try:
                now = self._call_clock()
            except Exception:
                raise ValueError(
                    "expires_at must be in the future") from None
            if not _finite_number(now) or expires_at <= now:
                raise ValueError("expires_at must be in the future")
        self._sweep_expired()
        # Preliminary check under the account lock only (concurrent
        # holds on different accounts still overlap here), then the
        # mutation under tx+account with a full recheck: the
        # hold/held_total/heap insert must not interleave with
        # reconcile's snapshot (it previously false-alarmed tamper on
        # a half-inserted hold under legitimate concurrency), and
        # acquiring tx while holding the account lock would invert
        # the tx -> account lock order and deadlock vs transfers.
        locks = self._lock_accounts([account])
        try:
            self._check_home([account], via_region)
            self._check_debitable(account, amount)
        finally:
            self._unlock(locks)
        with self._tx_locked([account]):
            self._check_home([account], via_region)
            self._check_debitable(account, amount)
            # Aggregate cap: each hold is <= MAX_AMOUNT, but a credit
            # (allow_negative) account could stack holds until
            # held_total passed MAX_BALANCE / int64 headroom and could
            # never fully capture (src balance is capped below).
            if self._held_total[account] + amount > MAX_BALANCE:
                raise LedgerError("held total overflow cap")
            # Atomic check+insert under _meta: the account lock alone
            # does not serialise the same hold_id on two different
            # accounts -- both could pass the existence check, the
            # second insert overwrote the first, and held_total leaked
            # (reconcile then failed; funds stuck reserved forever).
            with self._meta:
                if hold_id in self._holds:
                    raise LedgerError("hold exists")
                self._holds[hold_id] = {"account": account,
                                        "amount": amount,
                                        "state": "active",
                                        "expires_at": expires_at}
                self._held_total[account] += amount
                if expires_at is not None:
                    heapq.heappush(self._expiry_heap,
                                   (expires_at, hold_id))

    def release_hold(self, hold_id):
        self._guard_not_in_clock()
        if not _valid_id(hold_id):
            raise LedgerError("hold not active")
        self._sweep_expired()
        # Tx lock: state/held_total update must not interleave with
        # reconcile's snapshot (false tamper alarm, as in hold()).
        with self._tx_lock:
            h = self._holds.get(hold_id)
            if not h:
                raise LedgerError("hold not active")
            locks = self._lock_accounts([h["account"]])
            try:
                if h["state"] != "active":
                    raise LedgerError("hold not active")
                h["state"] = "released"
                self._held_total[h["account"]] -= h["amount"]
            finally:
                self._unlock(locks)

    def capture_hold(self, hold_id, dst, amount, idempotency_key,
                     via_region=None, client_id="default"):
        """Settle a hold: transfer amount (<=held) to dst atomically;
        uncaptured remainder released. Idempotent by key."""
        self._guard_not_in_clock()
        if not _valid_amount(amount):
            raise ValueError("amount")
        if not _valid_id(hold_id):
            raise LedgerError("hold not active")
        self._check_key(idempotency_key, client_id)
        self._check_via(via_region)
        self._require(dst)
        self._sweep_expired()
        h = self._holds.get(hold_id)
        if not h:
            raise LedgerError("hold not active")
        src = h["account"]
        if src == dst:
            raise ValueError("self transfer")
        cur = self._accounts[src]["currency"]
        if self._accounts[dst]["currency"] != cur:
            raise LedgerError("currency mismatch; use fx_transfer")
        fp = ("capture", hold_id, dst, amount)
        with self._tx_locked([src, dst]):
            hit = self._idem_hit(client_id, idempotency_key, fp)
            if hit:
                return hit
            if h["state"] != "active":
                raise LedgerError("hold not active")
            if h["expires_at"] is not None:
                # Re-check expiry inside the lock: the pre-lock sweep
                # is a TOCTOU window -- a hold expiring between sweep
                # and here must not still capture.
                try:
                    now = self._call_clock()
                except Exception:
                    raise LedgerError(
                        "clock returned non-finite time") from None
                if not _finite_number(now):
                    raise LedgerError("clock returned non-finite time")
                if h["expires_at"] <= now:
                    h["state"] = "expired"
                    self._held_total[src] -= h["amount"]
                    raise LedgerError("hold expired")
            if amount > h["amount"]:
                raise InsufficientFunds("capture exceeds held amount")
            self._check_home([src], via_region)
            self._check_not_system_source(src)
            if self._accounts[src]["frozen"]:
                self._record("frozen_debit_blocked", src)
                raise AccountFrozen(src)
            if self._balances[src] < amount and \
                    not self._accounts[src]["allow_negative"]:
                raise InsufficientFunds(src)
            tx_id = self._new_tx_id("tx", client_id, idempotency_key)
            entries = self._append_locked(
                tx_id, [(src, -amount, cur), (dst, amount, cur)], "transfer")
            h["state"] = "captured"
            self._held_total[src] -= h["amount"]
            receipt = Receipt(tx_id, idempotency_key, entries)
            self._idem[(client_id, idempotency_key)] = (fp, receipt)
            return receipt

    def balance(self, account):
        self._guard_not_in_clock()
        self._require(account)
        locks = self._lock_accounts([account])
        try:
            return self._balances[account]
        finally:
            self._unlock(locks)

    def available(self, account):
        self._guard_not_in_clock()
        self._require(account)
        self._sweep_expired()
        locks = self._lock_accounts([account])
        try:
            return self._balances[account] - self._held_total[account]
        finally:
            self._unlock(locks)

    def entries(self):
        self._guard_not_in_clock()
        with self._tx_lock:
            return tuple(self._entries)

    def entries_for_account(self, account, after_seq=0, limit=100):
        """Statement page, seq > after_seq: O(log n + page) via bisect."""
        self._guard_not_in_clock()
        self._require(account)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit 1..1000")
        if type(after_seq) is not int or after_seq < 0:
            raise ValueError("after_seq")
        with self._tx_lock:
            lst = self._by_account[account]
            i = bisect.bisect_right(lst, after_seq, key=lambda e: e.seq)
            return tuple(lst[i:i + limit])

    def balance_at(self, account, seq):
        """Balance after entry `seq` (0 = before any): O(log n)."""
        self._guard_not_in_clock()
        self._require(account)
        if type(seq) is not int or seq < 0:
            raise ValueError("seq")
        with self._tx_lock:
            lst = self._by_account[account]
            i = bisect.bisect_right(lst, seq, key=lambda e: e.seq)
            return self._prefix[account][i - 1] if i else 0

    def verify_chain(self):
        self._guard_not_in_clock()
        # A tampered plain-Lock (or deleted) tx_lock deadlocked here:
        # reconcile holds it and calls verify_chain, relying on RLock
        # re-entry. Report tamper instead of hanging.
        if type(getattr(self, "_tx_lock", None)) is not _RLOCK_TYPE:
            return False
        try:
            return self._verify_chain_locked()
        except Exception:
            return False

    def _verify_chain_locked(self):
        with self._tx_lock:
            # Exact container/field types: _entries tampered to a tuple
            # verified fine, then the next append crashed on .extend;
            # subclass field values can lie in equality/hash checks.
            if type(self._entries) is not list \
                    or type(self._seq) is not int \
                    or type(self._last_hash) is not str:
                return False
            prev, expect_seq = "GENESIS", 1
            for e in self._entries:
                if type(e) is not Entry \
                        or type(e.seq) is not int \
                        or type(e.tx_id) is not str \
                        or type(e.account_id) is not str \
                        or type(e.amount) is not int \
                        or type(e.currency) is not str \
                        or type(e.prev_hash) is not str \
                        or type(e.entry_hash) is not str \
                        or type(e.kind) is not str:
                    return False
                if e.seq != expect_seq or e.prev_hash != prev:
                    return False
                try:
                    payload = json.dumps(
                        [e.seq, e.tx_id, e.account_id, e.amount,
                         e.currency, e.kind, e.prev_hash],
                        separators=(",", ":"))
                    match = hmac.compare_digest(self._hash(payload),
                                                e.entry_hash)
                except (TypeError, ValueError):
                    return False  # tampered field types: report, not crash
                if not match:
                    return False
                prev, expect_seq = e.entry_hash, expect_seq + 1
            return prev == self._last_hash and expect_seq - 1 == self._seq

    def reconcile(self):
        """Rebuild from entries alone; check per-currency + per-tx
        zero-sum, no negative non-credit balance, held totals, chain,
        and that the derived indexes (per-account statement lists,
        prefix balances, tx index) exactly match the entries -- a
        tampered index previously made balance_at/statements lie
        while reconcile still reported ok. Also checks the other
        derived state entries imply: idempotency records (one per tx,
        covering every tx -- deletion previously let a retry
        double-apply after an intervening tx), the reversed set
        (derived from reversal txs), account meta invariants
        (reserved name <=> system, system => allow_negative + home =
        ledger region, canonical clearing name => its currency --
        flipping a clearing's system flag previously re-enabled
        minting while reconcile said ok), hold records + expiry heap
        (deleting a
        heap entry previously stuck held funds forever), and the
        per-account lock/held/balance/index key sets (a missing entry
        previously passed reconcile then raised KeyError), and the
        semantic form of every tx (fingerprint == legs, reversal ==
        exact negation, tx_id digest, captured-hold binding, prefix
        non-negative / final cap / held <= balance invariants,
        unaliased locks/audit/clock/containers).
        Returns (ok, rebuilt); reports ok=False on tamper, never raises."""
        self._guard_not_in_clock()
        if type(getattr(self, "_tx_lock", None)) is not _RLOCK_TYPE:
            return False, {}
        try:
            return self._reconcile_locked()
        except Exception:
            return False, {}  # garbage/deleted state: report, not crash

    def _reconcile_locked(self):
        with self._tx_lock:
            if type(self._accounts) is not dict \
                    or type(self._entries) is not list:
                return False, {}
            rebuilt = {a: 0 for a in self._accounts}
            per_cur, per_tx_cur, ok = {}, {}, True
            exp_by_acct = {a: [] for a in self._accounts}
            exp_prefix = {a: [] for a in self._accounts}
            exp_tx = {}
            for e in self._entries:
                if type(e) is not Entry:
                    ok = False
                    continue
                acct = e.account_id if type(e.account_id) is str \
                    else "?"
                if acct not in rebuilt:
                    ok = False
                    rebuilt[acct] = 0
                    exp_by_acct[acct] = []
                    exp_prefix[acct] = []
                amt = e.amount
                if (type(amt) is not int
                        or amt == 0 or abs(amt) > MAX_AMOUNT):
                    ok = False
                    amt = amt if type(amt) is int else 0
                meta = self._accounts.get(acct)
                if meta is not None and (type(meta) is not dict
                                         or e.currency
                                         != meta.get("currency")):
                    ok = False
                cur = e.currency if type(e.currency) is str else "?"
                rebuilt[acct] += amt
                per_cur[cur] = per_cur.get(cur, 0) + amt
                tx = e.tx_id if type(e.tx_id) is str else "?"
                k = (tx, cur)
                per_tx_cur[k] = per_tx_cur.get(k, 0) + amt
                exp_by_acct[acct].append(e)
                exp_prefix[acct].append(rebuilt[acct])
                exp_tx.setdefault(tx, []).append(e)
            ok = ok and exp_by_acct == self._by_account
            ok = ok and exp_prefix == self._prefix
            ok = ok and {t: tuple(v) for t, v in exp_tx.items()} \
                == self._tx_index
            ok = ok and all(v == 0 for v in per_cur.values())
            ok = ok and all(v == 0 for v in per_tx_cur.values())
            ok = ok and rebuilt == self._balances
            for acct, bal in rebuilt.items():
                meta = self._accounts.get(acct)
                if meta is not None and (type(meta) is not dict
                                         or (bal < 0 and not meta.get(
                                             "allow_negative"))):
                    ok = False
            for meta in self._accounts.values():
                if type(meta) is not dict \
                        or type(meta.get("currency")) is not str \
                        or type(meta.get("allow_negative")) is not bool \
                        or type(meta.get("frozen")) is not bool \
                        or type(meta.get("system")) is not bool:
                    ok = False
            # 100.0 == 100 in Python: a float-tampered balance/held
            # cache would pass plain equality and then propagate floats
            # through every later balance. Types are part of the check.
            for cache in (self._balances, self._held_total):
                if type(cache) is not dict or any(
                        type(v) is not int for v in cache.values()):
                    ok = False
            held = {}
            holds = self._holds.values() \
                if type(self._holds) is dict else []
            if type(self._holds) is not dict:
                ok = False
            for h in holds:
                if type(h) is not dict \
                        or type(h.get("account")) is not str \
                        or type(h.get("amount")) is not int:
                    ok = False
                    continue
                if not 1 <= h["amount"] <= MAX_AMOUNT:
                    ok = False
                    continue
                if h.get("state") == "active":
                    held[h["account"]] = held.get(h["account"], 0) \
                        + h["amount"]
            if type(self._held_total) is dict:
                ok = ok and all(
                    self._held_total.get(a, 0) == held.get(a, 0)
                    for a in set(held) | set(self._held_total))
            try:
                ok = ok and self._derived_state_ok(exp_tx)
            except Exception:
                ok = False  # garbage derived state: report, not crash
            return ok and self.verify_chain(), rebuilt

    def _derived_state_ok(self, exp_tx):
        """Invariants of derived state that entries imply (see
        reconcile docstring). Called under _tx_lock; exact types
        throughout so subclass equality/hash cannot lie a check true.

        Round 4: also validate what entries + fingerprints imply
        semantically -- fingerprint must exactly describe its tx's
        legs (a tampered fingerprint previously made a replay of a
        different amount return the original receipt as a duplicate
        while the honest replay conflicted), reversal legs must be
        the exact negation of the original, non-reversal tx_ids must
        carry the client/key digest they were minted with, a captured
        hold must be referenced by exactly one capture fingerprint
        (reactivating it previously allowed a second capture), prefix
        balances of non-credit accounts never went negative, final
        balances respect the cap, active held never exceeds a
        non-credit balance, holds never sit on system accounts, and
        locks/audit/clock/containers are the exact unaliased objects
        the constructor made (a shared account lock deadlocked the
        next transfer; a plain-Lock tx_lock deadlocked reconcile
        itself via verify_chain; an unbounded audit list dropped the
        ring cap)."""
        if not _valid_id(self.region, 64):
            return False
        if self._chain_key is not None and not (
                type(self._chain_key) is bytes
                and len(self._chain_key) >= 16):
            return False
        if not callable(self._clock):
            return False
        if type(self._meta) is not _LOCK_TYPE \
                or type(self._audit_lock) is not _LOCK_TYPE \
                or type(self._tx_lock) is not _RLOCK_TYPE:
            return False
        # Snapshot the audit ring under its lock: pre-tx rejections
        # (forged receipt, system source, FX-to-clearing) append from
        # threads that do not hold the tx lock, and iterating the
        # live deque while it mutated false-alarmed tamper (or raised
        # into the reconcile catch-all) under legitimate concurrency.
        with self._audit_lock:
            if type(self._audit) is not deque \
                    or self._audit.maxlen != AUDIT_CAP:
                return False
            audit_snapshot = tuple(self._audit)
        last_ts = None
        for item in audit_snapshot:
            if type(item) is not tuple or len(item) != 3:
                return False
            ts, event, detail = item
            if not (ts is None
                    or (type(ts) is int and abs(ts) <= 10 ** 18)
                    or (type(ts) is float and math.isfinite(ts))):
                return False
            if ts is not None:
                # _record clamps to append-order monotonic; a
                # decreasing audit ts is backdated/forged state.
                if last_ts is not None and ts < last_ts:
                    return False
                last_ts = ts
            if type(event) is not str or event not in _AUDIT_EVENTS \
                    or type(detail) is not str or len(detail) > 256:
                return False
        if type(getattr(self, "_local", None)) is not _LOCAL_TYPE:
            return False
        containers = (self._accounts, self._balances, self._held_total,
                      self._holds, self._entries, self._tx_index,
                      self._by_account, self._prefix, self._idem,
                      self._locks, self._reversed, self._expiry_heap,
                      self._audit, self._local)
        if len({id(c) for c in containers}) != len(containers):
            return False
        meta_ids = set()
        for acct, meta in self._accounts.items():
            if not _valid_account_id(acct) or type(meta) is not dict:
                return False
            if id(meta) in meta_ids:
                return False
            meta_ids.add(id(meta))
            if any(type(k) is not str for k in meta) or set(meta) != {
                    "currency", "home_region", "allow_negative",
                    "frozen", "system"}:
                return False
            cur = meta["currency"]
            if type(cur) is not str or not _CURRENCY.match(cur) \
                    or cur != cur.upper():
                return False
            if not _valid_id(meta["home_region"], 64):
                return False
            if any(type(meta[k]) is not bool for k in
                   ("allow_negative", "frozen", "system")):
                return False
            if meta["system"] != bool(_RESERVED.match(acct)) or (
                    not meta["system"] and acct.startswith("__")):
                return False
            if meta["system"] and not meta["allow_negative"]:
                return False
            # System accounts are only ever created by
            # _ensure_clearing with home = this ledger's region, and
            # a canonical clearing name encodes its currency.
            # Tampering either previously reconciled ok while fund()
            # then failed WrongRegion forever / that currency's
            # funding stayed poisoned.
            if meta["system"] and meta["home_region"] != self.region:
                return False
            canonical = _CANONICAL_CI.match(acct)
            if canonical and acct != (
                    f"__{'fx_' if canonical.group(1) else ''}"
                    f"clearing_{cur}__"):
                return False
        acct_keys = set(self._accounts)
        for cache in (self._balances, self._held_total,
                      self._by_account, self._prefix, self._locks):
            if type(cache) is not dict \
                    or any(type(k) is not str for k in cache) \
                    or set(cache) != acct_keys:
                return False
        if any(type(v) is not list
               or any(type(e) is not Entry for e in v)
               for v in self._by_account.values()):
            # Exact Entry, not just == vs the rebuilt index: an Entry
            # subclass with lying __eq__ reconciled ok while
            # statements displayed its forged amounts.
            return False
        if any(type(v) is not list
               or any(type(x) is not int for x in v)
               for v in self._prefix.values()):
            return False
        index_lists = (list(self._by_account.values())
                       + list(self._prefix.values())
                       + [self._entries, self._expiry_heap])
        if len({id(v) for v in index_lists}) != len(index_lists):
            return False
        if any(type(v) is not _LOCK_TYPE for v in self._locks.values()):
            return False
        lock_ids = [id(v) for v in self._locks.values()] + [
            id(self._meta), id(self._audit_lock), id(self._tx_lock)]
        if len(set(lock_ids)) != len(lock_ids):
            return False
        if type(self._tx_index) is not dict or any(
                type(k) is not str or type(v) is not tuple
                or any(type(e) is not Entry for e in v)
                for k, v in self._tx_index.items()):
            return False
        for acct, meta in self._accounts.items():
            bal = self._balances[acct]
            held = self._held_total[acct]
            if type(bal) is not int or type(held) is not int \
                    or abs(bal) > MAX_BALANCE \
                    or not 0 <= held <= MAX_BALANCE:
                return False
            if any(abs(p) > MAX_BALANCE for p in self._prefix[acct]):
                return False
            if not meta["allow_negative"] and (
                    bal < 0 or held > bal
                    or any(p < 0 for p in self._prefix[acct])):
                return False
        if type(self._holds) is not dict \
                or type(self._expiry_heap) is not list:
            return False
        hold_ids_seen = set()
        for hold_id, h in self._holds.items():
            if not _valid_id(hold_id) or type(h) is not dict \
                    or any(type(k) is not str for k in h) \
                    or set(h) != {"account", "amount", "state",
                                  "expires_at"}:
                return False
            if id(h) in hold_ids_seen:
                return False
            hold_ids_seen.add(id(h))
            if type(h["account"]) is not str \
                    or h["account"] not in self._accounts \
                    or self._accounts[h["account"]]["system"] \
                    or type(h["amount"]) is not int \
                    or not 1 <= h["amount"] <= MAX_AMOUNT \
                    or type(h["state"]) is not str \
                    or h["state"] not in ("active", "released",
                                          "captured", "expired") \
                    or (h["expires_at"] is not None
                        and not _finite_number(h["expires_at"])):
                return False
        reversal_txs = set()
        for tx, legs in exp_tx.items():
            if not _valid_id(tx, 8192) or not 2 <= len(legs) <= 4:
                return False
            for e in legs:
                if type(e.seq) is not int \
                        or type(e.tx_id) is not str or e.tx_id != tx \
                        or type(e.account_id) is not str \
                        or e.account_id not in self._accounts \
                        or type(e.amount) is not int or e.amount == 0 \
                        or abs(e.amount) > MAX_AMOUNT \
                        or type(e.currency) is not str \
                        or e.currency != self._accounts[
                            e.account_id]["currency"] \
                        or type(e.prev_hash) is not str \
                        or type(e.entry_hash) is not str \
                        or type(e.kind) is not str:
                    return False
            if len({e.kind for e in legs}) != 1:
                return False
            kind = legs[0].kind
            if kind == "reversal":
                if not tx.startswith(("rev-", "rev2-")):
                    return False
                reversal_txs.add(tx)
            elif kind.startswith("fx:"):
                note = kind[3:]
                if len(legs) != 4 or not tx.startswith("fx-") \
                        or (note and not _valid_id(note, 64)):
                    return False
            elif kind == "funding":
                if len(legs) != 2 or not tx.startswith("tx-"):
                    return False
            elif kind in PUBLIC_KINDS:
                if len(legs) > 3 or not tx.startswith("tx-") \
                        or (kind != "transfer" and len(legs) != 2):
                    return False
            else:
                return False
        if type(self._reversed) is not set \
                or any(type(x) is not str for x in self._reversed):
            return False
        if type(self._idem) is not dict \
                or len(self._idem) != len(exp_tx):
            return False
        seen_tx, seen_n, captured_holds, reversed_origs = \
            set(), set(), [], []
        for key_pair, value in self._idem.items():
            if type(key_pair) is not tuple or len(key_pair) != 2:
                return False
            client_id, key = key_pair
            if not _valid_id(client_id) \
                    or not _valid_id(key, MAX_KEY_LEN,
                                     allow_edge_space=True):
                return False
            if type(value) is not tuple or len(value) != 2:
                return False
            fingerprint, receipt = value
            if type(fingerprint) is not tuple or any(
                    type(x) not in (str, int) for x in fingerprint):
                return False
            if type(receipt) is not Receipt \
                    or receipt.duplicate is not False \
                    or type(receipt.idempotency_key) is not str \
                    or type(receipt.entries) is not tuple \
                    or any(type(e) is not Entry
                           for e in receipt.entries) \
                    or receipt.idempotency_key != key \
                    or type(receipt.tx_id) is not str \
                    or receipt.tx_id in seen_tx \
                    or receipt.entries != tuple(
                        exp_tx.get(receipt.tx_id, ())):
                return False
            seen_tx.add(receipt.tx_id)
            if not self._fingerprint_matches(
                    fingerprint, client_id, key, receipt.tx_id,
                    exp_tx, seen_n, captured_holds, reversed_origs):
                return False
        if seen_tx != set(exp_tx):
            return False
        # The reversed set is derived from reversal fingerprints
        # (each must name its original and carry the bounded tx_id
        # _reversal_tx_id mints for it), one per reversal tx.
        if len(reversed_origs) != len(reversal_txs) \
                or len(set(reversed_origs)) != len(reversed_origs) \
                or self._reversed != set(reversed_origs):
            return False
        if len(captured_holds) != len(set(captured_holds)) \
                or set(captured_holds) != {
                    hid for hid, h in self._holds.items()
                    if h["state"] == "captured"}:
            return False
        heap_counts = {}
        for item in self._expiry_heap:
            if type(item) is not tuple or len(item) != 2:
                return False
            expiry, hold_id = item
            if not _finite_number(expiry) or not _valid_id(hold_id):
                return False
            hold = self._holds.get(hold_id)
            if hold is None or hold["expires_at"] != expiry \
                    or type(hold["expires_at"]) is not type(expiry):
                return False
            heap_counts[hold_id] = heap_counts.get(hold_id, 0) + 1
            if heap_counts[hold_id] > 1:
                return False
        for i, item in enumerate(self._expiry_heap):
            for child in (2 * i + 1, 2 * i + 2):
                if child < len(self._expiry_heap) \
                        and self._expiry_heap[child] < item:
                    return False
        return all(heap_counts.get(hold_id) == 1
                   for hold_id, h in self._holds.items()
                   if h["state"] == "active"
                   and h["expires_at"] is not None)

    def _fingerprint_matches(self, fp, client_id, key, tx, exp_tx,
                             seen_n, captured_holds, reversed_origs):
        """One idempotency fingerprint must exactly describe its tx:
        same accounts/amounts/currency/kind as the stored legs, in
        the exact leg order the operation appends, with the source
        rules that operation enforces (system source only for
        funding; fx destination never its own clearing; capture
        bound to a captured hold). Reversal legs must negate the
        original exactly. Non-reversal tx_ids must carry the
        sequence number + client/key digest _new_tx_id minted."""
        legs = exp_tx[tx]
        kind = legs[0].kind
        got = [(e.account_id, e.amount, e.currency) for e in legs]
        if kind == "reversal":
            if len(fp) != 2 or fp[0] != "reverse" \
                    or type(fp[1]) is not str:
                return False
            orig = exp_tx.get(fp[1])
            if orig is None or tx != self._reversal_tx_id(fp[1]) \
                    or got != [(e.account_id, -e.amount, e.currency)
                               for e in orig]:
                return False
            reversed_origs.append(fp[1])
            return True
        m = _TX_ID.match(tx)
        if m is None or len(m.group(2)) > 18:
            return False
        prefix, n, digest = m.group(1), int(m.group(2)), m.group(3)
        if prefix != ("fx" if kind.startswith("fx:") else "tx") \
                or not 1 <= n <= len(exp_tx) or n in seen_n \
                or digest != hashlib.sha256(
                    f"{client_id}\x00{key}".encode()).hexdigest()[:16]:
            return False
        seen_n.add(n)
        accts = self._accounts
        if len(fp) == 5:  # transfer / funding
            src, dst, amount, cur, fp_kind = fp
            return type(src) is str and type(dst) is str \
                and type(amount) is int and type(cur) is str \
                and fp_kind == kind \
                and (kind == "funding" or kind in PUBLIC_KINDS) \
                and _valid_amount(amount) and src != dst \
                and src in accts and dst in accts \
                and accts[src]["currency"] == cur \
                and accts[dst]["currency"] == cur \
                and got == [(src, -amount, cur), (dst, amount, cur)] \
                and (accts[src]["system"] and not accts[dst]["system"]
                     and not (_CANONICAL_CI.match(src)
                              and src != f"__clearing_{cur}__")
                     if kind == "funding"
                     else not accts[src]["system"])
        if len(fp) == 7 and fp[0] == "fee_transfer":
            _, src, dst, amount, fee, fee_acct, cur = fp
            if kind != "transfer" or type(src) is not str \
                    or type(dst) is not str \
                    or type(amount) is not int or type(fee) is not int \
                    or type(fee_acct) is not str or type(cur) is not str \
                    or not _valid_amount(amount) \
                    or not 0 <= fee <= MAX_AMOUNT \
                    or amount + fee > MAX_AMOUNT \
                    or len({src, dst, fee_acct}) != 3 \
                    or any(a not in accts
                           or accts[a]["currency"] != cur
                           for a in (src, dst, fee_acct)) \
                    or accts[src]["system"]:
                return False
            want = [(src, -(amount + fee), cur), (dst, amount, cur)]
            if fee:
                want.append((fee_acct, fee, cur))
            return got == want
        if len(fp) == 4 and fp[0] == "capture":
            _, hold_id, dst, amount = fp
            hold = self._holds.get(hold_id) \
                if type(hold_id) is str else None
            if kind != "transfer" or hold is None \
                    or hold["state"] != "captured" \
                    or type(dst) is not str or type(amount) is not int \
                    or not _valid_amount(amount) \
                    or amount > hold["amount"] \
                    or dst not in accts:
                return False
            src = hold["account"]
            cur = accts[src]["currency"]
            if src == dst or accts[src]["system"] \
                    or accts[dst]["currency"] != cur \
                    or got != [(src, -amount, cur), (dst, amount, cur)]:
                return False
            captured_holds.append(hold_id)
            return True
        if len(fp) == 6 and fp[0] == "fx":
            _, src, dst, src_amount, dst_amount, note = fp
            if not kind.startswith("fx:") or note != kind[3:] \
                    or type(src) is not str or type(dst) is not str \
                    or type(src_amount) is not int \
                    or type(dst_amount) is not int \
                    or type(note) is not str \
                    or not _valid_amount(src_amount) \
                    or not _valid_amount(dst_amount) \
                    or src == dst or src not in accts \
                    or dst not in accts or accts[src]["system"]:
                return False
            sc, dc = accts[src]["currency"], accts[dst]["currency"]
            clr_sc = f"__fx_clearing_{sc}__"
            clr_dc = f"__fx_clearing_{dc}__"
            return sc != dc and dst not in (clr_sc, clr_dc) \
                and got == [(src, -src_amount, sc),
                            (clr_sc, src_amount, sc),
                            (clr_dc, -dst_amount, dc),
                            (dst, dst_amount, dc)]
        return False

    def fx_transfer(self, src, dst, src_amount, dst_amount,
                    idempotency_key, rate_note="", via_region=None,
                    client_id="default"):
        """FX: two balanced legs via per-currency clearing accounts.

        Honest boundary: dst_amount is a caller-supplied quote; this
        core cannot know the market rate. Production must pass a
        signed, expiring quote from pricing, or use fx_transfer_rate()
        where dst derives from an explicit rational rate. A caller who
        can invent dst_amount can invent dst-currency money -- an
        authorisation problem double-entry alone cannot fix."""
        self._guard_not_in_clock()
        if not (_valid_amount(src_amount) and _valid_amount(dst_amount)):
            raise ValueError("amounts")
        if type(rate_note) is not str or len(rate_note) > 64 \
                or (rate_note and not _valid_id(rate_note, 64)):
            raise ValueError("rate_note")
        return self._fx(src, dst, src_amount, dst_amount, idempotency_key,
                        rate_note, via_region, client_id)

    def fx_transfer_rate(self, src, dst, src_amount, rate_num, rate_den,
                         idempotency_key, via_region=None,
                         client_id="default"):
        """FX with dst = floor(src * rate_num/rate_den) minor units.
        Returns (receipt, remainder_num, rate_den): the fractional
        remainder of a dst minor unit stays with clearing (spread),
        never rounds the customer up, never vanishes from a balanced
        leg. Flooring to 0 dst units is rejected (dust must not vanish)."""
        self._guard_not_in_clock()
        if not _valid_amount(src_amount):
            raise ValueError("src_amount")
        for part in (rate_num, rate_den):
            if type(part) is not int or not 1 <= part <= MAX_RATE_PART:
                raise ValueError("rate parts must be positive ints <= 10^12")
        dst_amount, remainder = divmod(src_amount * rate_num, rate_den)
        if dst_amount == 0:
            raise LedgerError("fx amount floors to zero dst minor units")
        if dst_amount > MAX_AMOUNT:
            raise LedgerError("fx dst amount exceeds cap")
        receipt = self._fx(src, dst, src_amount, dst_amount,
                           idempotency_key, f"{rate_num}/{rate_den}",
                           via_region, client_id)
        return receipt, remainder, rate_den

    def _fx(self, src, dst, src_amount, dst_amount, idempotency_key,
            rate_note, via_region, client_id):
        self._check_key(idempotency_key, client_id)
        self._check_via(via_region)
        self._require(src)
        self._require(dst)
        self._check_not_system_source(src)
        if src == dst:
            raise ValueError("self transfer")
        sc, dc = (self._accounts[src]["currency"],
                  self._accounts[dst]["currency"])
        if sc == dc:
            raise LedgerError("same currency; use transfer")
        clr_sc, clr_dc = f"__fx_clearing_{sc}__", f"__fx_clearing_{dc}__"
        if dst in (clr_sc, clr_dc):
            # dst == dst-currency fx clearing: the -dst_amount clearing
            # leg and +dst_amount dst leg hit the same account and net
            # to zero -- src is debited, nobody is credited, money is
            # burned while the receipt shows a +dst_amount leg. (FX to
            # a *different* system account, e.g. repaying the funding
            # clearing, remains allowed.)
            self._record("fx_clearing_as_destination", dst)
            raise LedgerError(
                f"{dst} is the {dc} fx clearing account; "
                "cannot be the fx destination")
        self._sweep_expired()
        fp = ("fx", src, dst, src_amount, dst_amount, rate_note)
        ids = [src, dst, clr_sc, clr_dc]
        legs = [(src, -src_amount, sc), (clr_sc, src_amount, sc),
                (clr_dc, -dst_amount, dc), (dst, dst_amount, dc)]
        with self._tx_lock:
            hit = self._idem_hit(client_id, idempotency_key, fp)
            if hit:
                return hit
            self._check_home([src], via_region)
            # Pre-validate under the locks of accounts that already
            # exist, BEFORE creating the clearing accounts: a failed
            # or conflicting FX previously created both fx clearings
            # as a side effect (the fund() conflict case was fixed in
            # round 2; FX was not). tx_lock is held throughout, so no
            # other thread can create the clearings or append meanwhile;
            # a not-yet-existing clearing has balance 0, is unfrozen
            # and allow_negative, so its legs cannot fail pre-checks.
            locks = self._lock_accounts(
                [i for i in ids if i in self._accounts])
            try:
                for clr, cur in ((clr_sc, sc), (clr_dc, dc)):
                    acct = self._accounts.get(clr)
                    if acct is not None and (
                            not acct["system"]
                            or acct["currency"] != cur
                            or not acct["allow_negative"]):
                        raise LedgerError(
                            f"{clr} is not a {cur} clearing account")
                self._check_debitable(src, src_amount)
                if clr_dc in self._accounts:
                    self._check_debitable(clr_dc, dst_amount)
                projected = {}
                for acct, amt, _cur in legs:
                    projected[acct] = projected.get(
                        acct, self._balances.get(acct, 0)) + amt
                if any(abs(bal) > MAX_BALANCE
                       for bal in projected.values()):
                    raise LedgerError("balance overflow cap")
            finally:
                self._unlock(locks)
            for cur in (sc, dc):
                self._ensure_clearing(f"__fx_clearing_{cur}__", cur)
            locks = self._lock_accounts(ids)
            try:
                # Final checks under all account locks: freeze/hold may
                # have raced the clearing creation above. The
                # dst-currency clearing leg is a real debit of a system
                # account: freezing it (kill switch) must block FX,
                # exactly as freezing the funding clearing blocks fund().
                self._check_debitable(src, src_amount)
                self._check_debitable(clr_dc, dst_amount)
                tx_id = self._new_tx_id("fx", client_id, idempotency_key)
                entries = self._append_locked(tx_id, legs,
                                              f"fx:{rate_note}")
                r = Receipt(tx_id, idempotency_key, entries)
                self._idem[(client_id, idempotency_key)] = (fp, r)
                return r
            finally:
                self._unlock(locks)

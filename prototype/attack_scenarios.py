"""Distinct attack-scenario catalog + execution harness (26 Dec 2026).

A scenario is a distinct combination of categorical dimensions
(actor/input class x account state x timing/clock x failure mode)
with a stated invariant -- NOT a seeded random value change in the
same template (that is test_option4_fuzz_10k.py, counted separately).
Every catalogued scenario is executed against ledger.py and checks:
  * rejection leaves balances and entries unchanged (audit/sweep aside)
  * success preserves per-currency zero-sum, no negative balance or
    available funds on non-credit accounts, and reconcile() == ok
  * no exception type outside the documented rejection types escapes
Tamper scenarios additionally state whether reconcile() must detect
the edit or whether it is a known indistinguishable privileged-state
residual (frozen/home/allow_negative flips look like legit state).

Run:  python3 attack_scenarios.py [--catalog]
Exit code is non-zero if any invariant is violated.
"""
import itertools
import sys
import threading
from decimal import Decimal
from fractions import Fraction

from ledger import (
    MAX_AMOUNT, AccountFrozen, Entry, IdempotencyConflict,
    InsufficientFunds, Ledger, LedgerError, Receipt, UnknownAccount,
    bps_fee, split_amount,
)

REJECT = (ValueError, LedgerError)  # UnknownAccount/InsufficientFunds/
# AccountFrozen/IdempotencyConflict all subclass LedgerError.

RESULTS = []          # (family, scenario_id, ok, detail)
SEEN = set()


def record(family, sid, ok, detail=""):
    assert sid not in SEEN, f"duplicate scenario {sid}"
    SEEN.add(sid)
    RESULTS.append((family, sid, ok, detail))


def invariants(L):
    ok, rebuilt = L.reconcile()
    if not ok:
        return "reconcile False"
    per_cur = {}
    for e in L.entries():
        per_cur[e.currency] = per_cur.get(e.currency, 0) + e.amount
    if any(v != 0 for v in per_cur.values()):
        return f"per-currency sum {per_cur}"
    for acct, meta in L._accounts.items():
        if not meta["allow_negative"]:
            if L.balance(acct) < 0:
                return f"negative balance {acct}"
            if L.available(acct) < 0:
                return f"negative available {acct}"
    return None


def attempt(family, sid, L, fn):
    """Run fn; check rejection-atomicity or success invariants."""
    before_bal = dict(L._balances)
    before_entries = len(L._entries)
    try:
        fn()
    except REJECT:
        if dict(L._balances) != before_bal \
                or len(L._entries) != before_entries:
            record(family, sid, False, "rejection mutated balances/entries")
            return
        bad = invariants(L)
        record(family, sid, bad is None, bad or "")
    except Exception as e:  # undocumented exception type escapes
        record(family, sid, False, f"escaped {type(e).__name__}: {e}")
    else:
        bad = invariants(L)
        record(family, sid, bad is None, bad or "")


def base(fund_alice=1_000):
    L = Ledger()
    for a in ("alice", "bob", "fees"):
        L.open_account(a)
    L.open_account("usd", "USD")
    if fund_alice:
        L.fund("alice", fund_alice, "fund-alice")
    return L


# ---------------------------------------------------------------- F1
def f1_transfer_matrix():
    fam = "F1 transfer src-state x dst-state x amount-class"
    src_states = ["funded", "empty", "frozen", "held-partial",
                  "held-full", "credit", "system", "foreign-home"]
    dst_states = ["normal", "frozen", "system", "foreign-home",
                  "same-as-src", "unknown"]
    amounts = ["one", "exact-available", "available-plus-1", "max",
               "zero", "negative", "float", "decimal"]
    for src_s, dst_s, amt_c in itertools.product(
            src_states, dst_states, amounts):
        sid = f"F1/{src_s}/{dst_s}/{amt_c}"
        L = base()
        src = "alice"
        if src_s == "empty":
            src = "bob"
        elif src_s == "frozen":
            L.freeze_account("alice")
        elif src_s == "held-partial":
            L.hold("alice", 600, "h")
        elif src_s == "held-full":
            L.hold("alice", 1_000, "h")
        elif src_s == "credit":
            L.open_account("credit", allow_negative=True)
            src = "credit"
        elif src_s == "system":
            src = "__clearing_INR__"
        elif src_s == "foreign-home":
            L.open_account("eu-acct", home_region="eu")
            L.fund("eu-acct", 1_000, "fund-eu")
            src = "eu-acct"
        dst = "bob"
        if dst_s == "frozen":
            L.freeze_account("bob")
        elif dst_s == "system":
            dst = "__clearing_INR__"
        elif dst_s == "foreign-home":
            L.open_account("eu-dst", home_region="eu")
            dst = "eu-dst"
        elif dst_s == "same-as-src":
            dst = src
        elif dst_s == "unknown":
            dst = "ghost"
        avail = L.available(src) if src in L._accounts else 0
        amt = {"one": 1, "exact-available": max(avail, 1),
               "available-plus-1": avail + 1, "max": MAX_AMOUNT,
               "zero": 0, "negative": -5, "float": 1.5,
               "decimal": Decimal(5)}[amt_c]
        attempt(fam, sid, L,
                lambda: L.transfer(src, dst, amt, "k"))


# ---------------------------------------------------------------- F2
def f2_fund_matrix():
    fam = "F2 fund dst-state x clearing-class x amount-class"
    dsts = ["normal", "frozen", "system", "unknown", "foreign-home",
            "near-cap"]
    clearings = ["default", "exact-canonical", "custom", "case-variant",
                 "fx-pool", "wrong-currency", "user-account", "falsy",
                 "huge-name"]
    amounts = ["one", "max", "zero", "negative", "float"]
    for dst_s, clr_c, amt_c in itertools.product(dsts, clearings, amounts):
        sid = f"F2/{dst_s}/{clr_c}/{amt_c}"
        L = base()
        dst = "bob"
        if dst_s == "frozen":
            L.freeze_account("bob")
        elif dst_s == "system":
            dst = "__clearing_INR__"
        elif dst_s == "unknown":
            dst = "ghost"
        elif dst_s == "foreign-home":
            L.open_account("eu-dst", home_region="eu")
            dst = "eu-dst"
        elif dst_s == "near-cap":
            for i in range(9):
                L.fund("bob", MAX_AMOUNT, f"cap{i}",
                       clearing=f"__cap{i}__")
        clr = {"default": None, "exact-canonical": "__clearing_INR__",
               "custom": "__treasury__", "case-variant": "__CLEARING_INR__",
               "fx-pool": "__fx_clearing_INR__",
               "wrong-currency": "__clearing_USD__",
               "user-account": "alice", "falsy": "",
               "huge-name": "__" + "x" * 300 + "__"}[clr_c]
        amt = {"one": 1, "max": MAX_AMOUNT, "zero": 0, "negative": -1,
               "float": 2.5}[amt_c]
        attempt(fam, sid, L,
                lambda: L.fund(dst, amt, "k", clearing=clr))


# ---------------------------------------------------------------- F3
def f3_hold_capture_matrix():
    fam = "F3 hold-state x capture-amount x dst-state x src-state"
    hold_states = ["active", "released", "captured", "expired", "unknown"]
    cap_amounts = ["partial", "exact", "over", "zero", "negative"]
    dsts = ["normal", "frozen", "system", "same-as-src", "unknown",
            "foreign-currency"]
    src_states = ["normal", "frozen-after-hold"]
    for hs, ca, dst_s, src_s in itertools.product(
            hold_states, cap_amounts, dsts, src_states):
        sid = f"F3/{hs}/{ca}/{dst_s}/{src_s}"
        now = [1_000.0]
        L = Ledger(clock=lambda: now[0])
        for a in ("alice", "bob"):
            L.open_account(a)
        L.open_account("usd", "USD")
        L.fund("alice", 1_000, "f")
        if hs != "unknown":
            L.hold("alice", 400, "h", expires_at=2_000.0)
            if hs == "released":
                L.release_hold("h")
            elif hs == "captured":
                L.capture_hold("h", "bob", 400, "cap0")
            elif hs == "expired":
                now[0] = 3_000.0
        if src_s == "frozen-after-hold":
            L.freeze_account("alice")
        dst = {"normal": "bob", "system": "__clearing_INR__",
               "same-as-src": "alice", "unknown": "ghost",
               "foreign-currency": "usd"}.get(dst_s, "bob")
        if dst_s == "frozen":
            L.freeze_account("bob")
        amt = {"partial": 100, "exact": 400, "over": 401, "zero": 0,
               "negative": -1}[ca]
        attempt(fam, sid, L,
                lambda: L.capture_hold("h", dst, amt, "cap"))


# ---------------------------------------------------------------- F4
def _orig_tx(L, kind):
    if kind == "transfer":
        return L.transfer("alice", "bob", 100, "orig")
    if kind == "fund":
        return L.fund("bob", 100, "orig")
    if kind == "fee":
        return L.transfer_with_fee("alice", "bob", 100, 10, "fees", "orig")
    if kind == "fx":
        return L.fx_transfer("alice", "usd", 830, 10, "orig")
    if kind == "capture":
        L.hold("alice", 100, "h")
        return L.capture_hold("h", "bob", 100, "orig")
    r = L.transfer("alice", "bob", 100, "orig0")
    return L.reverse(r, "orig")


def f4_reverse_matrix():
    fam = "F4 reverse orig-kind x receipt-class x state"
    kinds = ["transfer", "fund", "fee", "fx", "capture", "reversal"]
    receipts = ["honest", "forged-entries", "forged-txid",
                "other-ledger", "subclass-eq", "amount-altered"]
    states = ["funds-present", "funds-spent", "dst-frozen", "dst-held",
              "already-reversed", "replay-same-key"]
    for kind, rc, state in itertools.product(kinds, receipts, states):
        sid = f"F4/{kind}/{rc}/{state}"
        L = base(10_000)
        r = _orig_tx(L, kind)
        if state == "funds-spent":
            # Spend bob's credited money where the orig credited bob.
            try:
                L.transfer("bob", "fees", L.balance("bob"), "spend")
            except REJECT:
                pass
        elif state == "dst-frozen":
            L.freeze_account("bob")
        elif state == "dst-held":
            if L.balance("bob") > 0:
                L.hold("bob", L.balance("bob"), "hb")
        elif state == "already-reversed":
            try:
                L.reverse(r, "rev-first")
            except REJECT:
                pass
        elif state == "replay-same-key":
            try:
                L.reverse(r, "rev")
            except REJECT:
                pass
        use = r
        if rc == "forged-entries":
            use = Receipt(r.tx_id, "x", ())
        elif rc == "forged-txid":
            use = Receipt("tx-999-0000000000000000", "x", r.entries)
        elif rc == "other-ledger":
            L2 = base(10_000)
            use = _orig_tx(L2, kind)
            # Make it genuinely foreign: different amount history.
            L2.transfer("alice", "bob", 7, "extra")
            use = Receipt(use.tx_id, use.idempotency_key,
                          tuple(Entry(e.seq + 100, e.tx_id, e.account_id,
                                      e.amount, e.currency, e.prev_hash,
                                      e.entry_hash, e.kind)
                                for e in use.entries))
        elif rc == "subclass-eq":
            class EvilEntry(Entry):
                def __eq__(self, other):
                    return True

                __hash__ = Entry.__hash__
            use = Receipt(r.tx_id, "x", tuple(
                EvilEntry(e.seq, e.tx_id, e.account_id, -e.amount,
                          e.currency, e.prev_hash, e.entry_hash, e.kind)
                for e in r.entries))
        elif rc == "amount-altered":
            use = Receipt(r.tx_id, "x", tuple(
                Entry(e.seq, e.tx_id, e.account_id, e.amount * 9,
                      e.currency, e.prev_hash, e.entry_hash, e.kind)
                for e in r.entries))
        attempt(fam, sid, L, lambda: L.reverse(use, "rev"))


# ---------------------------------------------------------------- F5
def f5_fx_matrix():
    fam = "F5 fx src-state x dst-state x amount-class"
    srcs = ["funded", "empty", "frozen", "held-full", "system",
            "foreign-home"]
    dsts = ["normal", "frozen", "own-fx-clearing", "other-system",
            "same-currency", "unknown"]
    amounts = ["valid", "src-zero", "dst-zero", "max-max", "float-src",
               "dust-rate"]
    for src_s, dst_s, amt_c in itertools.product(srcs, dsts, amounts):
        sid = f"F5/{src_s}/{dst_s}/{amt_c}"
        L = base(10_000)
        src = "alice"
        if src_s == "empty":
            L.open_account("empty")
            src = "empty"
        elif src_s == "frozen":
            L.freeze_account("alice")
        elif src_s == "held-full":
            L.hold("alice", 10_000, "h")
        elif src_s == "system":
            L.fx_transfer("alice", "usd", 83, 1, "seed-fx")
            src = "__fx_clearing_INR__"
        elif src_s == "foreign-home":
            L.open_account("eu-src", home_region="eu")
            L.fund("eu-src", 10_000, "fund-eu")
            src = "eu-src"
        dst = {"normal": "usd", "frozen": "usd",
               "own-fx-clearing": "__fx_clearing_USD__",
               "other-system": "__clearing_USD__",
               "same-currency": "bob", "unknown": "ghost"}[dst_s]
        if dst_s == "frozen":
            L.freeze_account("usd")
        if dst_s == "other-system":
            L.fund("usd", 1, "seed-usd")  # creates __clearing_USD__
        if amt_c == "dust-rate":
            fn = lambda: L.fx_transfer_rate(src, dst, 10, 1, 10_000, "k")
        else:
            sa, da = {"valid": (830, 10), "src-zero": (0, 10),
                      "dst-zero": (830, 0),
                      "max-max": (MAX_AMOUNT, MAX_AMOUNT),
                      "float-src": (83.0, 1)}[amt_c]
            fn = lambda: L.fx_transfer(src, dst, sa, da, "k")
        attempt(fam, sid, L, fn)


# ---------------------------------------------------------------- F6
def _do_op(L, op, key, variant, client_id="default"):
    """variant: same / diff-amount / diff-dst payload vs the base op."""
    amt = 100 if variant != "diff-amount" else 101
    dst = "bob" if variant != "diff-dst" else "fees"
    if op == "transfer":
        return L.transfer("alice", dst, amt, key, client_id=client_id)
    if op == "fund":
        return L.fund(dst, amt, key, client_id=client_id)
    if op == "fee":
        fee_dst = "fees" if dst == "bob" else "bob"
        return L.transfer_with_fee("alice", dst, amt, 10, fee_dst, key,
                                   client_id=client_id)
    if op == "fx":
        usd_dst = "usd" if variant != "diff-dst" else "usd2"
        return L.fx_transfer("alice", usd_dst, amt * 83 // 10,
                             amt // 10 or 1, key, client_id=client_id)
    if op == "capture":
        return L.capture_hold("h", dst, amt, key, client_id=client_id)
    r = L._idem[("default", "orig-for-reverse")][1]
    return L.reverse(r, key, client_id=client_id)


def f6_idempotency_matrix():
    fam = "F6 idempotency first-op x second-op x payload x client"
    ops = ["transfer", "fund", "fee", "fx", "capture", "reverse"]
    for first, second, payload, client in itertools.product(
            ops, ops, ["same", "diff-amount", "diff-dst"],
            ["same-client", "other-client"]):
        sid = f"F6/{first}/{second}/{payload}/{client}"
        L = base(100_000)
        L.open_account("usd2", "USD")
        L.hold("alice", 1_000, "h")
        L.transfer("alice", "bob", 50, "orig-for-reverse")
        try:
            _do_op(L, first, "shared-key", "same")
        except REJECT:
            pass
        def second_call():
            return _do_op(L, second, "shared-key", payload,
                          client_id="default" if client == "same-client"
                          else "other")

        attempt(fam, sid, L, second_call)
        # Extra invariant: same-client replay/conflict never appends
        # a second copy of the first op's legs silently -- attempt()
        # already checks atomicity on rejection; on success the
        # zero-sum/reconcile checks cover a legitimately new op.


# ---------------------------------------------------------------- F7
def f7_identifier_matrix():
    fam = "F7 identifier-class x position"
    classes = {
        "nfd-twin": "cafe\u0301", "fullwidth": "\uff41lice",
        "variation-selector": "alice\ufe0f", "unassigned": "alice\u0378",
        "private-use": "alice\ue000", "edge-space": "alice ",
        "reserved-prefix": "__alice", "canonical-variant": "__CLEARING_INR__",
        "bidi-override": "alice\u202e", "zero-width": "al\u200bice",
        "surrogate": "alice\ud800", "control": "alice\x01",
        "huge": "x" * 600, "empty": "", "punct-only": "...",
        "cyrillic-twin": "\u0430lice", "normal-unicode": "खाता-१",
    }
    positions = ["open-account", "hold-id", "client-id", "key",
                 "home-region", "currency", "clearing"]
    for cls, value in classes.items():
        for pos in positions:
            sid = f"F7/{cls}/{pos}"
            L = base()
            if pos == "open-account":
                fn = lambda: L.open_account(value)
            elif pos == "hold-id":
                fn = lambda: L.hold("alice", 1, value)
            elif pos == "client-id":
                fn = lambda: L.transfer("alice", "bob", 1, "k",
                                        client_id=value)
            elif pos == "key":
                fn = lambda: L.transfer("alice", "bob", 1, value)
            elif pos == "home-region":
                fn = lambda: L.open_account("new-acct", home_region=value)
            elif pos == "currency":
                fn = lambda: L.open_account("new-acct", currency=value)
            else:
                fn = lambda: L.fund("bob", 1, "k", clearing=value)
            attempt(fam, sid, L, fn)


# ---------------------------------------------------------------- F8
def f8_clock_matrix():
    fam = "F8 clock-class x op x hold-state"
    clocks = {
        "normal": lambda: 1_500.0, "backwards": lambda: 0.0,
        "forward-jump": lambda: 10 ** 12,
        "raising": lambda: (_ for _ in ()).throw(RuntimeError("boom")),
        "nan": lambda: float("nan"), "inf": lambda: float("inf"),
        "decimal": lambda: Decimal(1500), "str": lambda: "1500",
        "bool": lambda: True, "huge-int": lambda: 10 ** 400,
        "negative-huge": lambda: -10 ** 400,
    }
    ops = ["hold-create", "capture", "release", "transfer",
           "available", "fund"]
    hold_states = ["none", "active-expiring", "active-no-expiry",
                   "already-expired"]
    for clock_c, clock in clocks.items():
        for op, hs in itertools.product(ops, hold_states):
            sid = f"F8/{clock_c}/{op}/{hs}"
            now = [1_000.0]
            L = Ledger(clock=lambda: now[0])
            for a in ("alice", "bob"):
                L.open_account(a)
            L.fund("alice", 1_000, "f")
            if hs == "active-expiring":
                L.hold("alice", 400, "h", expires_at=2_000.0)
            elif hs == "active-no-expiry":
                L.hold("alice", 400, "h")
            elif hs == "already-expired":
                L.hold("alice", 400, "h", expires_at=2_000.0)
                now[0] = 3_000.0
                L.available("alice")  # sweep it expired
            L._clock = clock
            fn = {
                "hold-create": lambda: L.hold(
                    "alice", 100, "h2", expires_at=2_000.0),
                "capture": lambda: L.capture_hold("h", "bob", 100, "cap"),
                "release": lambda: L.release_hold("h"),
                "transfer": lambda: L.transfer("alice", "bob", 100, "t"),
                "available": lambda: L.available("alice"),
                "fund": lambda: L.fund("bob", 100, "f2"),
            }[op]
            # available() legitimately returns a value; attempt()
            # treats success + invariants as pass.
            attempt(fam, sid, L, fn)


# ---------------------------------------------------------------- F9
def f9_tamper_matrix():
    fam = "F9 tamper-target x ledger-state (reconcile detection)"
    # target -> must reconcile detect it?  Privileged-state flips are
    # indistinguishable from legit state: known residual, recorded
    # as such rather than counted as a violation.
    targets = {
        "balance-cache": True, "held-total": True, "prefix": True,
        "by-account-index": True, "tx-index": True,
        "idem-delete": True, "idem-fingerprint": True,
        "reversed-delete": True, "system-flag": True,
        "allow-negative-flip": False, "frozen-flip": False,
        "home-region-flip": False, "heap-delete": True,
        "hold-amount": True, "audit-forge": False,
        "lock-alias": True, "entry-amount": True, "last-hash": True,
        "seq": True, "receipt-subclass": True,
    }
    states = ["empty", "funded", "with-hold", "with-fx", "with-reversal"]
    for target, must_detect in targets.items():
        for state in states:
            sid = f"F9/{target}/{state}"
            L = Ledger()
            for a in ("alice", "bob"):
                L.open_account(a)
            L.open_account("usd", "USD")
            r = None
            if state != "empty":
                L.fund("alice", 10_000, "f")
                r = L.transfer("alice", "bob", 100, "k")
            if state == "with-hold":
                L.hold("alice", 500, "h", expires_at=9_999_999_999.0)
            elif state == "with-fx":
                L.fx_transfer("alice", "usd", 830, 10, "fx")
            elif state == "with-reversal" and r is not None:
                L.reverse(r, "rev")
            if not L.reconcile()[0]:
                record(fam, sid, False, "pre-tamper reconcile False")
                continue
            # Apply tamper; skip (record as not-applicable pass with
            # note) when the state has nothing to tamper with.
            applied = True
            try:
                if target == "balance-cache":
                    L._balances["alice"] += 1
                elif target == "held-total":
                    L._held_total["alice"] += 1
                elif target == "prefix":
                    if L._prefix["alice"]:
                        L._prefix["alice"][-1] += 1
                    else:
                        applied = False
                elif target == "by-account-index":
                    if L._by_account["alice"]:
                        L._by_account["alice"] = L._by_account["alice"][::-1]
                    else:
                        applied = False
                elif target == "tx-index":
                    if L._tx_index:
                        L._tx_index.pop(next(iter(L._tx_index)))
                    else:
                        applied = False
                elif target == "idem-delete":
                    if L._idem:
                        L._idem.pop(next(iter(L._idem)))
                    else:
                        applied = False
                elif target == "idem-fingerprint" and L._idem:
                    k = next(iter(L._idem))
                    fp, rc = L._idem[k]
                    L._idem[k] = (("tampered",) + tuple(fp[1:]), rc)
                elif target == "reversed-delete":
                    if L._reversed:
                        L._reversed.clear()
                    else:
                        applied = False
                elif target == "system-flag":
                    if "__clearing_INR__" in L._accounts:
                        L._accounts["__clearing_INR__"]["system"] = False
                    else:
                        L._accounts["alice"]["system"] = True
                elif target == "allow-negative-flip":
                    L._accounts["alice"]["allow_negative"] = True
                elif target == "frozen-flip":
                    L._accounts["alice"]["frozen"] = True
                elif target == "home-region-flip":
                    L._accounts["alice"]["home_region"] = "eu"
                elif target == "heap-delete":
                    if L._expiry_heap:
                        L._expiry_heap.clear()
                    else:
                        applied = False
                elif target == "hold-amount":
                    if L._holds:
                        next(iter(L._holds.values()))["amount"] += 1
                    else:
                        applied = False
                elif target == "audit-forge":
                    L._audit.append((None, "insufficient_funds", "alice"))
                elif target == "lock-alias":
                    L._locks["bob"] = L._locks["alice"]
                elif target == "entry-amount":
                    if L._entries:
                        e = L._entries[0]
                        L._entries[0] = Entry(
                            e.seq, e.tx_id, e.account_id, e.amount + 1,
                            e.currency, e.prev_hash, e.entry_hash, e.kind)
                    else:
                        applied = False
                elif target == "last-hash":
                    L._last_hash = "0" * 64
                elif target == "seq":
                    L._seq += 1
                elif target == "receipt-subclass":
                    if L._idem:
                        class LyingTuple(tuple):
                            def __eq__(self, other):
                                return True

                            def __ne__(self, other):
                                return False
                        k = next(iter(L._idem))
                        fp, rc = L._idem[k]
                        L._idem[k] = (fp, Receipt(
                            rc.tx_id, rc.idempotency_key, LyingTuple(())))
                    else:
                        applied = False
                else:
                    applied = False
            except Exception as e:
                record(fam, sid, False, f"tamper setup {e}")
                continue
            if not applied:
                record(fam, sid, True, "n/a: nothing to tamper in state")
                continue
            detected = not L.reconcile()[0]
            if must_detect:
                record(fam, sid, detected,
                       "" if detected else "tamper NOT detected")
            else:
                record(fam, sid, True,
                       "known residual: indistinguishable privileged "
                       f"state (detected={detected})")


# --------------------------------------------------------------- F10
def f10_concurrency_matrix():
    fam = "F10 race-pair x thread-count x contention"
    races = ["capture-vs-release", "capture-vs-capture",
             "reverse-vs-reverse", "transfer-vs-freeze", "hold-same-id",
             "same-key-transfer", "opposite-transfer",
             "reconcile-vs-writes"]
    for race, nthreads, contention in itertools.product(
            races, [2, 8], ["same-account", "disjoint"]):
        sid = f"F10/{race}/threads{nthreads}/{contention}"
        L = base(100_000)
        L.open_account("carol")
        L.fund("carol", 100_000, "fund-carol")
        r0 = L.transfer("alice", "bob", 100, "orig")
        L.hold("alice", 400, "h")
        errors, false_alarms = [], []

        def guard(fn):
            try:
                fn()
            except REJECT:
                pass
            except Exception as e:
                errors.append(e)

        def make(i):
            pair = ("alice", "bob") if contention == "same-account" \
                else (("alice", "bob") if i % 2 == 0
                      else ("carol", "fees"))
            if race == "capture-vs-release":
                return (lambda: L.capture_hold("h", "bob", 400, f"cap{i}")
                        if i % 2 == 0 else L.release_hold("h"))
            if race == "capture-vs-capture":
                return lambda: L.capture_hold("h", "bob", 400, f"cap{i}")
            if race == "reverse-vs-reverse":
                return lambda: L.reverse(r0, f"rev{i}")
            if race == "transfer-vs-freeze":
                return (lambda: L.transfer(pair[0], pair[1], 10, f"t{i}")
                        if i % 2 == 0 else L.freeze_account(pair[0]))
            if race == "hold-same-id":
                return lambda: L.hold(pair[0], 100, "shared-hold")
            if race == "same-key-transfer":
                return lambda: L.transfer("alice", "bob", 10, "same-key")
            if race == "opposite-transfer":
                a, b = pair if i % 2 == 0 else (pair[1], pair[0])
                return lambda: L.transfer(a, b, 10, f"t{i}")
            # reconcile-vs-writes
            if i % 2 == 0:
                def rec():
                    for _ in range(20):
                        if not L.reconcile()[0]:
                            false_alarms.append(1)
                return rec
            return lambda: L.transfer(pair[0], pair[1], 10, f"t{i}")

        ts = [threading.Thread(target=guard, args=(make(i),))
              for i in range(nthreads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
        alive = any(t.is_alive() for t in ts)
        if race == "transfer-vs-freeze":
            L.unfreeze_account("alice")
            L.unfreeze_account("carol")
        bad = invariants(L)
        ok = not alive and not errors and not false_alarms and bad is None
        record(fam, sid, ok,
               f"alive={alive} errors={errors[:1]} "
               f"false_alarms={len(false_alarms)} {bad or ''}")


# --------------------------------------------------------------- F11
def f11_boundary_matrix():
    fam = "F11 boundary-arithmetic function x boundary-class"
    # split: weight-pattern x total-class
    patterns = {
        "single": [1], "equal": [1, 1, 1], "zero-included": [0, 5, 0],
        "huge-weight": [MAX_AMOUNT, 1], "many": [1] * 1_000,
        "generator": (x for x in [3, 1]), "dict": {1: 2},
        "subclass-weight": [type("E", (int,), {})(1), 1],
        "all-zero": [0, 0], "negative": [1, -1],
    }
    for pat, weights in patterns.items():
        for total_c, total in [("zero", 0), ("one", 1),
                               ("prime", 999_983), ("max", MAX_AMOUNT)]:
            sid = f"F11/split/{pat}/{total_c}"
            w = (x for x in [3, 1]) if pat == "generator" else weights
            try:
                parts = split_amount(total, w)
                ok = sum(parts) == total and all(
                    type(p) is int and p >= 0 for p in parts)
                record(fam, sid, ok, f"parts sum {sum(parts)}")
            except ValueError:
                record(fam, sid, True, "rejected")
            except Exception as e:
                record(fam, sid, False, f"escaped {type(e).__name__}")
    # bps fee: bps-class x rounding x amount-class
    for bps in [0, 1, 5_000, 9_999, 10_000, 10_001]:
        for rounding in ["floor", "ceil", "half_even", "bogus"]:
            for amt_c, amt in [("zero", 0), ("one", 1), ("odd", 999),
                               ("max", MAX_AMOUNT)]:
                sid = f"F11/bps/{bps}/{rounding}/{amt_c}"
                try:
                    fee = bps_fee(amt, bps, rounding)
                    ok = type(fee) is int and 0 <= fee <= amt
                    record(fam, sid, ok, f"fee {fee}")
                except ValueError:
                    record(fam, sid, True, "rejected")
                except Exception as e:
                    record(fam, sid, False, f"escaped {type(e).__name__}")
    # fx rate: rate-class x src-amount-class
    rates = {"one-to-one": (1, 1), "dust": (1, 10 ** 12),
             "huge": (10 ** 12, 1), "zero-num": (0, 1),
             "zero-den": (1, 0), "over-cap": (10 ** 13, 1),
             "float": (1.5, 1), "reducible": (2, 4)}
    for rate_c, (num, den) in rates.items():
        for amt_c, amt in [("one", 1), ("typical", 8_300),
                           ("max", MAX_AMOUNT)]:
            sid = f"F11/fx-rate/{rate_c}/{amt_c}"
            L = base(MAX_AMOUNT)
            attempt(fam, sid, L, lambda: L.fx_transfer_rate(
                "alice", "usd", amt, num, den, "k"))


# --------------------------------------------------------------- F12
def f12_type_matrix():
    fam = "F12 op x bad-amount-type"
    class EvilInt(int):
        def __lt__(self, o):
            return True

        def __le__(self, o):
            return True

    bad = {"zero": 0, "negative": -1, "over-max": MAX_AMOUNT + 1,
           "bool": True, "float": 1.0, "nan": float("nan"),
           "inf": float("inf"), "decimal": Decimal(5),
           "fraction": Fraction(1, 2), "str": "5", "bytes": b"5",
           "none": None, "list": [5], "evil-int": EvilInt(-5)}
    ops = ["transfer", "fund", "hold", "capture", "fee", "fx",
           "split", "bps"]
    for op, (type_c, amt) in itertools.product(ops, bad.items()):
        sid = f"F12/{op}/{type_c}"
        L = base()
        L.hold("alice", 400, "h")
        fn = {
            "transfer": lambda: L.transfer("alice", "bob", amt, "k"),
            "fund": lambda: L.fund("bob", amt, "k"),
            "hold": lambda: L.hold("alice", amt, "h2"),
            "capture": lambda: L.capture_hold("h", "bob", amt, "k"),
            "fee": lambda: L.transfer_with_fee(
                "alice", "bob", 100, amt, "fees", "k"),
            "fx": lambda: L.fx_transfer("alice", "usd", amt, 1, "k"),
            "split": lambda: split_amount(amt, [1, 1]),
            "bps": lambda: bps_fee(amt, 100),
        }[op]
        if op in ("split", "bps"):
            try:
                fn()
                # split total 0 and bps amount 0 are documented valid.
                record(fam, sid, amt == 0,
                       "accepted" if amt != 0 else "documented valid")
            except ValueError:
                record(fam, sid, True, "rejected")
            except Exception as e:
                record(fam, sid, False, f"escaped {type(e).__name__}")
        else:
            # fee=0 is documented valid; everything else must reject
            # or (capture exact etc.) succeed with invariants intact.
            attempt(fam, sid, L, fn)



# ---------------------------------------------------------------- F13
def f13_round11_matrix():
    """Round 11: re-entrant clock x nested op, audit backdating
    patterns, and reconcile gaps found that round."""
    fam = "F13 round11 clock-reentry/audit/reconcile"
    nested_ops = {
        "transfer": lambda L: L.transfer("carol", "dave", 50, "nested"),
        "freeze": lambda L: L.freeze_account("carol"),
        "balance": lambda L: L.balance("alice"),
        "reconcile": lambda L: L.reconcile(),
    }
    # Trigger 1: audit _record during a frozen-transfer rejection.
    # Trigger 2: in-lock expiry recheck during capture.
    # Nested op must be blocked inside the clock; outer outcome and
    # balances must be exactly as without the re-entrant clock.
    for trigger, (nested_c, nested) in itertools.product(
            ("frozen-rejection-audit", "capture-expiry-recheck"),
            nested_ops.items()):
        sid = f"F13/clock-reentry/{trigger}/{nested_c}"
        L = Ledger(clock=lambda: 1_000.0)
        for a in ("alice", "bob", "carol", "dave"):
            L.open_account(a)
        L.fund("alice", 500, "f1")
        L.fund("carol", 500, "f2")
        blocked = []
        calls = [0]
        if trigger == "capture-expiry-recheck":
            L.hold("alice", 200, "h", expires_at=2_000.0)
        else:
            L.freeze_account("alice")

        def clock(L=L, nested=nested, blocked=blocked, calls=calls,
                  trigger=trigger):
            calls[0] += 1
            # Capture: call 1 is the pre-lock sweep, call 2 the
            # in-lock recheck. Frozen rejection: first audit clock.
            if calls[0] == (2 if trigger == "capture-expiry-recheck"
                            else 1):
                try:
                    nested(L)
                    blocked.append(False)
                except LedgerError:
                    blocked.append(True)
            return 1_000.0

        L._clock = clock
        try:
            if trigger == "capture-expiry-recheck":
                L.capture_hold("h", "bob", 200, "cap")
                outer_ok = L.balance("bob") == 200
            else:
                try:
                    L.transfer("alice", "bob", 100, "k")
                    outer_ok = False
                except LedgerError:
                    outer_ok = L.balance("bob") == 0
            ok = (blocked == [True] and outer_ok
                  and L.balance("dave") == 0
                  and L.balance("carol") == 500
                  and invariants(L) is None)
            record(fam, sid, ok, "" if ok else
                   f"blocked={blocked} outer_ok={outer_ok}")
        except Exception as e:
            record(fam, sid, False, f"escaped {type(e).__name__}: {e}")
    # Audit timestamps: append-order monotonic under any clock
    # pattern (broken-clock None entries interleaved).
    patterns = {
        "backwards": [2_000.0, 1_000.0, 500.0],
        "equal": [1_000.0, 1_000.0, 1_000.0],
        "forward": [500.0, 1_000.0, 2_000.0],
        "broken-middle": [2_000.0, "bad", 500.0],
        "negative": [-5.0, -10.0, -1.0],
        "int-float-mix": [2_000, 1_500.5, 1_500],
    }
    for pat_c, seq in patterns.items():
        sid = f"F13/audit-monotonic/{pat_c}"
        now = [seq[0]]
        L = Ledger(clock=lambda: now[0])
        L.open_account("alice")
        for v in seq:
            now[0] = v
            L.freeze_account("alice")
            L.unfreeze_account("alice")
        ts = [t for t, _, _ in L.audit_log() if t is not None]
        ok = (ts == sorted(ts) and L.reconcile()[0])
        record(fam, sid, ok, "" if ok else f"ts={ts}")
    # Reconcile gaps: each tamper must be detected.
    class LyingEntry(Entry):
        def __eq__(self, other):
            return True

        __hash__ = object.__hash__

    def forged(entries):
        return tuple(LyingEntry(
            e.seq, e.tx_id, e.account_id, 999_999, e.currency,
            e.prev_hash, e.entry_hash, e.kind) for e in entries)

    for target in ("receipt-entry-subclass", "statement-entry-subclass",
                   "funding-from-fx-clearing", "audit-backdated",
                   "clock-guard-state"):
        sid = f"F13/reconcile-gap/{target}"
        L = base()
        r = L.transfer("alice", "bob", 100, "k")
        if target == "receipt-entry-subclass":
            fp, rc = L._idem[("default", "k")]
            L._idem[("default", "k")] = (fp, Receipt(
                rc.tx_id, rc.idempotency_key, forged(rc.entries)))
        elif target == "statement-entry-subclass":
            L._by_account["bob"] = list(forged(L._by_account["bob"]))
        elif target == "funding-from-fx-clearing":
            L._ensure_clearing("__fx_clearing_INR__", "INR")
            with L._tx_lock:
                tx = L._new_tx_id("tx", "default", "evil")
                entries = L._append_locked(
                    tx, [("__fx_clearing_INR__", -500, "INR"),
                         ("alice", 500, "INR")], "funding")
                L._idem[("default", "evil")] = (
                    ("__fx_clearing_INR__", "alice", 500, "INR",
                     "funding"), Receipt(tx, "evil", entries))
        elif target == "audit-backdated":
            L.freeze_account("alice")
            L._audit[-1] = (1.0, "account_frozen", "alice")
            # ensure an earlier larger ts exists
            L._audit.appendleft((9_999.0, "account_unfrozen", "alice"))
        elif target == "clock-guard-state":
            L._local = object()
        detected = not L.reconcile()[0]
        record(fam, sid, detected,
               "" if detected else "tamper NOT detected")


FAMILIES = [f1_transfer_matrix, f2_fund_matrix, f3_hold_capture_matrix,
            f4_reverse_matrix, f5_fx_matrix, f6_idempotency_matrix,
            f7_identifier_matrix, f8_clock_matrix, f9_tamper_matrix,
            f10_concurrency_matrix, f11_boundary_matrix,
            f12_type_matrix, f13_round11_matrix]


def main():
    for fn in FAMILIES:
        fn()
    from collections import Counter
    per_family = Counter(f for f, _, _, _ in RESULTS)
    failures = [(f, s, d) for f, s, ok, d in RESULTS if not ok]
    residuals = [(f, s) for f, s, ok, d in RESULTS
                 if ok and "known residual" in d]
    na = [(f, s) for f, s, ok, d in RESULTS if ok and d.startswith("n/a")]
    print("Attack scenario catalog (distinct categorical combinations,")
    print("executed against ledger.py; seeded fuzz counted separately)")
    print(f"{'family':58s} scenarios")
    for fam in sorted(per_family):
        print(f"{fam:58s} {per_family[fam]}")
    print(f"{'TOTAL distinct scenarios executed':58s} {len(RESULTS)}")
    print(f"invariant violations: {len(failures)}")
    for fam, sid, detail in failures:
        print(f"  VIOLATION {sid}: {detail}")
    print(f"known-residual scenarios (indistinguishable privileged "
          f"state): {len(residuals)}")
    print(f"n/a scenarios (nothing to tamper in that state): {len(na)}")
    if "--catalog" in sys.argv:
        print("\nScenario IDs:")
        for fam, sid, ok, detail in RESULTS:
            print(f"{sid}\t{'ok' if ok else 'VIOLATION'}\t{detail}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

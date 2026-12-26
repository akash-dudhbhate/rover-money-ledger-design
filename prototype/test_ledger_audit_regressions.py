"""Regression tests from the adversarial bug-finder audits (25 Dec 2026).

Headline bug: reserved clearing/system accounts could be named as the
*source* of a caller transfer/FX/hold. Clearing accounts are
allow_negative, so the debit always succeeded -- money was minted,
contradicting the design doc's "users cannot name as a source" claim.
Also pinned: regex "$" trailing-newline bypass, hold-id race across
accounts, capture-after-expiry TOCTOU, float/bool zero fee, unbounded
audit detail, reconcile blind to statement/tx index tampering, frozen
system accounts still debiting.
"""
import hashlib
import json
import threading
import time
import unittest
from decimal import Decimal

import ledger as ledger_module
from ledger import (
    MAX_AMOUNT, MAX_BALANCE, AccountFrozen, Entry, IdempotencyConflict,
    InsufficientFunds, Ledger, LedgerError, Receipt, UnknownAccount,
    bps_fee, split_amount,
)


def make():
    L = Ledger()
    for a in ("alice", "bob", "fees"):
        L.open_account(a)
    L.open_account("usd", "USD")
    L.fund("alice", 10_000, "fund-1")
    L.fund("usd", 10_000, "fund-2")
    L.fx_transfer("usd", "alice", 100, 100, "fx-1")  # creates fx clearings
    return L


class TestSystemAccountCannotBeSource(unittest.TestCase):
    def test_transfer_from_clearing_cannot_mint(self):
        L = make()
        with self.assertRaises(LedgerError):
            L.transfer("__clearing_INR__", "bob", 10 ** 12, "k1")
        self.assertEqual(L.balance("bob"), 0)
        self.assertIn("system_account_as_source",
                      [e[1] for e in L.audit_log()])

    def test_fee_transfer_from_clearing_cannot_mint(self):
        L = make()
        with self.assertRaises(LedgerError):
            L.transfer_with_fee("__clearing_INR__", "bob", 100, 1,
                                "fees", "k2")
        self.assertEqual(L.balance("bob"), 0)

    def test_fx_from_fx_clearing_cannot_mint(self):
        L = make()
        with self.assertRaises(LedgerError):
            L.fx_transfer("__fx_clearing_USD__", "alice", 10 ** 9,
                          10 ** 9, "k3")
        with self.assertRaises(LedgerError):
            L.fx_transfer_rate("__fx_clearing_USD__", "alice", 10 ** 9,
                               1, 1, "k3b")

    def test_hold_on_clearing_cannot_capture_mint(self):
        L = make()
        with self.assertRaises(LedgerError):
            L.hold("__clearing_INR__", 10 ** 9, "h1")
        self.assertEqual(L.balance("bob"), 0)

    def test_fund_into_system_account_rejected(self):
        L = make()
        with self.assertRaises(LedgerError):
            L.fund("__fx_clearing_INR__", 500, "k5")

    def test_internal_system_legs_still_work(self):
        # Funding, FX clearing legs and verified reversal of funding
        # legitimately debit system accounts and must keep working.
        L = make()
        r = L.fund("bob", 700, "f3")
        L.reverse(r, "rev-f3")
        self.assertEqual(L.balance("bob"), 0)
        L.hold("alice", 500, "h")
        L.capture_hold("h", "bob", 500, "cap")
        self.assertEqual(L.balance("bob"), 500)
        self.assertTrue(L.reconcile()[0])


class TestRegexNewlineBypass(unittest.TestCase):
    def test_currency_trailing_newline_rejected(self):
        L = Ledger()
        with self.assertRaises(ValueError):
            L.open_account("x", "INR\n")

    def test_clearing_name_trailing_newline_rejected(self):
        L = Ledger()
        L.open_account("y")
        with self.assertRaises(ValueError):
            L.fund("y", 100, "f", clearing="__clr__\n")
        self.assertNotIn("__clr__\n", L._accounts)


class TestHoldRaceAndExpiry(unittest.TestCase):
    def test_same_hold_id_two_accounts_exactly_one_wins(self):
        L = Ledger()
        L.open_account("a")
        L.open_account("b")
        L.fund("a", 1_000, "f1")
        L.fund("b", 1_000, "f2")
        # Widen the check-then-insert window deterministically: both
        # threads pass the preliminary debitable check before either
        # inserts. (Round 5: the insert itself is tx-serialised with
        # a recheck, so only the first, preliminary round barriers.)
        orig = L._check_debitable
        barrier = threading.Barrier(2)
        calls = []

        def slow(acct, amt):
            calls.append(acct)
            if len(calls) <= 2:
                barrier.wait(timeout=5)
            return orig(acct, amt)

        L._check_debitable = slow
        results = []

        def mk(acct):
            try:
                L.hold(acct, 100, "same-id")
                results.append("ok")
            except LedgerError:
                results.append("rejected")

        ts = [threading.Thread(target=mk, args=(x,)) for x in ("a", "b")]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=10)
        self.assertEqual(sorted(results), ["ok", "rejected"])
        self.assertEqual(L._held_total["a"] + L._held_total["b"], 100)
        self.assertTrue(L.reconcile()[0])

    def test_capture_after_expiry_moment_rejected(self):
        now = [1_000.0]
        L = Ledger(clock=lambda: now[0])
        L.open_account("a")
        L.open_account("b")
        L.fund("a", 1_000, "f")
        L.hold("a", 500, "h", expires_at=1_010.0)
        orig_sweep = L._sweep_expired

        def sweep_then_time_passes():
            orig_sweep()
            now[0] = 2_000.0  # expiry passes after sweep, before capture

        L._sweep_expired = sweep_then_time_passes
        with self.assertRaises(LedgerError):
            L.capture_hold("h", "b", 500, "cap")
        self.assertEqual(L.balance("b"), 0)
        L._sweep_expired = orig_sweep
        self.assertEqual(L.available("a"), 1_000)  # hold freed, not stuck
        self.assertTrue(L.reconcile()[0])

    def test_already_expired_hold_rejected(self):
        now = [1_000.0]
        L = Ledger(clock=lambda: now[0])
        L.open_account("a")
        L.fund("a", 100, "f")
        with self.assertRaises(ValueError):
            L.hold("a", 50, "h", expires_at=999.0)
        self.assertEqual(L.available("a"), 100)


class TestTypeAndCapHardening(unittest.TestCase):
    def test_bps_fee_float_bool_zero_rejected(self):
        for bad in (0.0, False, 100.0, True):
            with self.assertRaises(ValueError):
                bps_fee(bad, 100)
        self.assertEqual(bps_fee(0, 100), 0)
        self.assertIsInstance(bps_fee(10_000, 100), int)

    def test_split_amount_caps(self):
        with self.assertRaises(ValueError):
            split_amount(10, [10 ** 100, 1])
        with self.assertRaises(ValueError):
            split_amount(10, [1] * 10_001)
        self.assertEqual(split_amount(10, [1, 1]), [5, 5])

    def test_forged_receipt_shape_capped_and_audit_bounded(self):
        L = make()
        with self.assertRaises(LedgerError):
            L.reverse(Receipt("x" * 1_000_000, "k", ()), "r1")
        with self.assertRaises(LedgerError):
            L.reverse(Receipt("tx-1", "k", ["not", "entries"]), "r2")
        self.assertTrue(all(len(d) <= 256
                            for _, _, d in L.audit_log()))

    def test_via_region_type_validated_on_replay(self):
        L = make()
        L.transfer("alice", "bob", 10, "k")
        with self.assertRaises(ValueError):
            L.transfer("alice", "bob", 10, "k", via_region=12345)
        # A different *valid* region on replay still returns the
        # original receipt (idempotency), by design.
        self.assertTrue(L.transfer("alice", "bob", 10, "k",
                                   via_region="eu").duplicate)

    def test_bidi_and_c1_control_ids_rejected(self):
        L = Ledger()
        with self.assertRaises(ValueError):
            L.open_account("evil\u202egnp")
        with self.assertRaises(ValueError):
            L.open_account("bad\x85id")


class TestFreezeAndReconcileIndexes(unittest.TestCase):
    def test_frozen_clearing_blocks_funding(self):
        L = make()
        L.freeze_account("__clearing_INR__")
        with self.assertRaises(AccountFrozen):
            L.fund("bob", 100, "frozen-fund")
        L.unfreeze_account("__clearing_INR__")
        L.fund("bob", 100, "after-unfreeze")
        self.assertEqual(L.balance("bob"), 100)

    def test_reconcile_detects_statement_index_tamper(self):
        L = make()
        L.transfer("alice", "bob", 100, "t")
        L._prefix["bob"][-1] = 999_999
        self.assertFalse(L.reconcile()[0])

        L = make()
        L.transfer("alice", "bob", 100, "t")
        L._by_account["bob"].pop()
        L._prefix["bob"].pop()
        self.assertFalse(L.reconcile()[0])

    def test_reconcile_detects_tx_index_tamper(self):
        L = make()
        L._tx_index["tx-fake"] = L._tx_index[next(iter(L._tx_index))]
        self.assertFalse(L.reconcile()[0])

    def test_reconcile_never_raises_on_tampered_types(self):
        L = make()
        e = L._entries[-1]
        object.__setattr__(e, "amount", "lots")
        ok, _ = L.reconcile()  # must report, not crash
        self.assertFalse(ok)
        self.assertFalse(L.verify_chain())


class TestFrozenFxClearingKillSwitch(unittest.TestCase):
    """Second audit: FX debited the dst-currency clearing leg without a
    frozen check, so freezing __fx_clearing_USD__ (the kill switch that
    blocks fund() via the funding clearing) did not stop FX minting
    spendable USD against INR."""

    def test_frozen_fx_clearing_blocks_fx_and_rate(self):
        L = make()  # fx clearings exist, usd funded
        L.freeze_account("__fx_clearing_USD__")
        before = (L.balance("alice"), L.balance("usd"),
                  L.balance("__fx_clearing_USD__"), len(L.entries()))
        # alice (INR) -> usd debits the frozen USD clearing leg
        with self.assertRaises(AccountFrozen):
            L.fx_transfer("alice", "usd", 8_300, 100, "fx-frozen")
        with self.assertRaises(AccountFrozen):
            L.fx_transfer_rate("alice", "usd", 8_300, 1, 83, "fx-frozen2")
        self.assertEqual(before, (L.balance("alice"), L.balance("usd"),
                                  L.balance("__fx_clearing_USD__"),
                                  len(L.entries())))
        # Exact replay of the pre-freeze FX still returns the original
        # receipt (idempotency, no new debit); failed keys not consumed.
        self.assertTrue(
            L.fx_transfer("usd", "alice", 100, 100, "fx-1").duplicate)
        L.unfreeze_account("__fx_clearing_USD__")
        L.fx_transfer("alice", "usd", 8_300, 100, "fx-frozen")
        self.assertTrue(L.reconcile()[0])

    def test_frozen_credit_leg_clearing_still_lands(self):
        L = make()
        # usd->alice credits __fx_clearing_USD__ and debits
        # __fx_clearing_INR__: freezing the credit leg does not block,
        # freezing the debit leg does.
        L.freeze_account("__fx_clearing_USD__")
        L.fx_transfer("usd", "alice", 100, 100, "fx-credit-leg")
        L.freeze_account("__fx_clearing_INR__")
        with self.assertRaises(AccountFrozen):
            L.fx_transfer("usd", "alice", 100, 100, "fx-debit-leg")
        self.assertTrue(L.reconcile()[0])


class TestClearingNamePoisoning(unittest.TestCase):
    """Second audit: fund() accepted any reserved clearing name, so
    funding an INR account via __clearing_USD__ created that name as an
    INR system account and permanently broke all USD funding/FX."""

    def test_canonical_name_wrong_currency_rejected_not_poisoned(self):
        L = Ledger()
        L.open_account("inr", "INR")
        L.open_account("usd", "USD")
        for name in ("__clearing_USD__", "__fx_clearing_USD__",
                     "__clearing_usd__"):
            with self.assertRaises(ValueError):
                L.fund("inr", 100, f"poison-{name}", clearing=name)
            self.assertNotIn(name, L._accounts)
        L.fund("usd", 100, "usd-ok")          # USD funding unharmed
        L.fund("inr", 10_000, "inr-ok")
        L.fx_transfer("inr", "usd", 830, 10, "fx-ok")  # FX unharmed
        self.assertTrue(L.reconcile()[0])

    def test_matching_and_custom_clearing_names_still_work(self):
        L = Ledger()
        L.open_account("inr", "INR")
        L.fund("inr", 100, "f1", clearing="__clearing_INR__")
        L.fund("inr", 100, "f2", clearing="__treasury_inr__")
        self.assertEqual(L.balance("inr"), 200)
        self.assertTrue(L.reconcile()[0])

    def test_fund_conflict_creates_no_clearing_account(self):
        L = Ledger()
        L.open_account("a")
        L.fund("a", 100, "k")
        with self.assertRaises(IdempotencyConflict):
            L.fund("a", 100, "k", clearing="__brand_new__")
        self.assertNotIn("__brand_new__", L._accounts)
        self.assertTrue(L.fund("a", 100, "k").duplicate)
        self.assertEqual(L.balance("a"), 100)


class TestOpenAccountRace(unittest.TestCase):
    """Second audit: _open inserted _accounts before the per-account
    lock/balance/indexes, so a concurrent balance/transfer/freeze on a
    half-opened account raised KeyError instead of UnknownAccount."""

    def _paused_open(self, L, name):
        entered, release = threading.Event(), threading.Event()
        real_lock, armed = threading.Lock, [True]

        def fake_lock(*a, **kw):
            lock = real_lock(*a, **kw)
            if armed[0]:
                armed[0] = False
                entered.set()
                release.wait(timeout=5)
            return lock

        class Shim:
            Lock = staticmethod(fake_lock)
            RLock = threading.RLock

        orig = ledger_module.threading
        ledger_module.threading = Shim
        t = threading.Thread(target=L.open_account, args=(name,))
        t.start()
        self.assertTrue(entered.wait(timeout=5))
        return t, release, orig

    def test_half_opened_account_is_unknown_not_keyerror(self):
        L = Ledger()
        L.open_account("src")
        L.fund("src", 1_000, "f")
        t, release, orig = self._paused_open(L, "new")
        try:
            with self.assertRaises(UnknownAccount):
                L.balance("new")
            with self.assertRaises(UnknownAccount):
                L.transfer("src", "new", 1, "t")
            with self.assertRaises(UnknownAccount):
                L.freeze_account("new")
        finally:
            release.set()
            ledger_module.threading = orig
        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(L.balance("new"), 0)
        L.transfer("src", "new", 1, "t")
        self.assertEqual(L.balance("new"), 1)

    def test_reconcile_during_open_never_false_tamper(self):
        L = Ledger()
        L.open_account("src")
        L.fund("src", 1_000, "f")
        t, release, orig = self._paused_open(L, "new")
        result = []
        rt = threading.Thread(
            target=lambda: result.append(L.reconcile()[0]))
        rt.start()
        time.sleep(0.2)
        release.set()
        ledger_module.threading = orig
        t.join(timeout=5)
        rt.join(timeout=5)
        self.assertEqual(result, [True])


class TestIdentifierAndTypeCrashes(unittest.TestCase):
    def test_surrogate_zero_width_separator_ids_rejected(self):
        L = make()
        for bad in ("x\ud800", "alice\u200b", "a\u2028b", "\ufeffx"):
            with self.assertRaises(ValueError):
                L.open_account(bad)
            with self.assertRaises(ValueError):
                L.transfer("alice", "bob", 1, f"k{bad}")
        # Ordinary unicode ids/keys still work.
        L.open_account("खाता-१")
        L.transfer("alice", "खाता-१", 1, "ключ-✓")
        self.assertEqual(L.balance("खाता-१"), 1)

    def test_huge_int_expiry_ok_bad_expiry_types_rejected(self):
        L = make()
        L.hold("alice", 100, "h-huge", expires_at=10 ** 400)
        self.assertEqual(L.available("alice"), 10_000)  # 10_100 - 100 held
        L.capture_hold("h-huge", "bob", 100, "cap-huge")
        for bad in (float("inf"), float("nan"), Decimal("9999999999"),
                    True, "soon"):
            with self.assertRaises(ValueError):
                L.hold("alice", 1, f"h-{bad!r}", expires_at=bad)

    def test_unhashable_kind_and_bad_weights_and_clock(self):
        L = make()
        for kind in (["transfer"], None, 42, b"transfer"):
            with self.assertRaises(ValueError):
                L.transfer("alice", "bob", 1, f"k-{kind!r}", kind=kind)
        for weights in (None, {1: 1}, "12", 42):
            with self.assertRaises(ValueError):
                split_amount(10, weights)
        with self.assertRaises(ValueError):
            Ledger(clock=12345)

    def test_raising_clock_does_not_mask_real_error(self):
        def boom():
            raise RuntimeError("clock broken")
        L = Ledger(clock=boom)
        L.open_account("a")
        L.open_account("b")
        L.fund("a", 100, "f")  # no audit record, no expiring holds
        L.freeze_account("a")  # audit record must not mask success
        with self.assertRaises(AccountFrozen):
            L.transfer("a", "b", 1, "t")
        with self.assertRaises(InsufficientFunds):
            L.transfer("b", "a", 1, "t2")

    def test_broken_clock_sweep_fails_closed_capture_raises(self):
        now = [1_000.0]
        L = Ledger(clock=lambda: now[0])
        L.open_account("a")
        L.open_account("b")
        L.fund("a", 1_000, "f")
        L.hold("a", 800, "h", expires_at=1_010.0)
        now[0] = "not-a-time"
        L.transfer("a", "b", 200, "t")  # within available; sweep skips
        with self.assertRaises(InsufficientFunds):
            L.transfer("a", "b", 1, "t2")  # held funds stay reserved
        with self.assertRaises(LedgerError):
            L.capture_hold("h", "b", 800, "cap")


class TestReconcileTamperRobustness(unittest.TestCase):
    def test_garbage_state_reports_not_raises(self):
        for mutate, chain_ok in (
                (lambda L: L._entries.append("garbage"), False),
                (lambda L: setattr(L, "_entries", 12345), False),
                (lambda L: setattr(L, "_seq", 2.0), False),
                # entries intact: chain verifies, reconcile still fails
                (lambda L: setattr(L, "_accounts", "garbage"), True),
                (lambda L: L._holds.update(x="garbage"), True),
                (lambda L: setattr(L, "_held_total", "garbage"), True)):
            L = make()
            mutate(L)
            ok, _ = L.reconcile()
            self.assertFalse(ok)
            self.assertEqual(L.verify_chain(), chain_ok)

    def test_float_cache_and_meta_type_tamper_detected(self):
        L = make()
        L._balances["alice"] = float(L._balances["alice"])  # == int!
        self.assertFalse(L.reconcile()[0])
        L = make()
        L._held_total["alice"] = 0.0
        self.assertFalse(L.reconcile()[0])
        L = make()
        L._accounts["__clearing_INR__"]["allow_negative"] = "yes"
        self.assertFalse(L.reconcile()[0])

    def test_hold_amount_tamper_detected(self):
        L = make()
        L.hold("alice", 500, "h")
        L._holds["h"]["amount"] = -500
        L._held_total["alice"] = -500  # consistent but impossible
        self.assertFalse(L.reconcile()[0])


class TestReplayAndMoneyNegatives(unittest.TestCase):
    def test_cross_op_replay_diff_payload_conflicts(self):
        L = make()
        L.transfer("alice", "bob", 100, "k")
        L.hold("alice", 100, "h")
        other = L.transfer("alice", "bob", 1, "other")
        for attempt in (
                lambda: L.transfer("alice", "bob", 101, "k"),
                lambda: L.transfer("alice", "fees", 100, "k"),
                lambda: L.transfer("alice", "bob", 100, "k",
                                   kind="payout"),
                lambda: L.transfer_with_fee("alice", "bob", 100, 0,
                                            "fees", "k"),
                lambda: L.fx_transfer("alice", "usd", 100, 1, "k"),
                lambda: L.capture_hold("h", "bob", 100, "k"),
                lambda: L.fund("bob", 100, "k"),
                lambda: L.reverse(other, "k")):
            with self.assertRaises(IdempotencyConflict):
                attempt()
        # Conflicts never overwrite the original; exact replay (incl.
        # lower-case currency spelling) still duplicates, Decimal/float
        # amount spellings are rejected, never treated as the same tx.
        self.assertTrue(L.transfer("alice", "bob", 100, "k",
                                   currency="inr").duplicate)
        for amt in (Decimal(100), 100.0, True):
            with self.assertRaises(ValueError):
                L.transfer("alice", "bob", amt, "k")
        self.assertEqual(L.balance("bob"), 101)
        self.assertTrue(L.reconcile()[0])

    def test_bad_amounts_everywhere_no_state_change(self):
        L = make()
        L.hold("alice", 1_000, "h")
        n = len(L.entries())
        bad = (0, -1, Decimal(10), 10.0, True, MAX_AMOUNT + 1,
               float("nan"), float("inf"), "10", None)
        for amt in bad:
            for attempt in (
                    lambda amt=amt: L.transfer("alice", "bob", amt,
                                               f"a{amt!r}"),
                    lambda amt=amt: L.fund("bob", amt, f"b{amt!r}"),
                    lambda amt=amt: L.hold("alice", amt, f"h{amt!r}"),
                    lambda amt=amt: L.capture_hold("h", "bob", amt,
                                                   f"c{amt!r}"),
                    lambda amt=amt: L.fx_transfer("alice", "usd", amt, 1,
                                                  f"d{amt!r}"),
                    lambda amt=amt: L.fx_transfer_rate(
                        "alice", "usd", amt, 1, 83, f"e{amt!r}")):
                with self.assertRaises((ValueError, LedgerError)):
                    attempt()
        self.assertEqual(len(L.entries()), n)
        self.assertEqual(L.available("alice"), 9_100)
        self.assertTrue(L.reconcile()[0])

    def test_failed_attempts_never_consume_key(self):
        L = make()
        with self.assertRaises(InsufficientFunds):
            L.transfer("bob", "alice", 5, "k1")
        L.transfer("alice", "bob", 5, "k1")  # diff payload, same key
        with self.assertRaises(LedgerError):
            L.transfer("alice", "bob", 5, "k2", via_region="eu")
        L.transfer("alice", "bob", 6, "k2")
        L.freeze_account("alice")
        with self.assertRaises(AccountFrozen):
            L.transfer("alice", "bob", 5, "k3")
        L.unfreeze_account("alice")
        L.transfer("alice", "bob", 7, "k3")
        self.assertTrue(L.reconcile()[0])

    def test_overflow_cap_atomic_and_key_reusable(self):
        L = Ledger()
        L.open_account("credit", allow_negative=True)
        L.open_account("vault")
        L.open_account("bob")
        for i in range(9):
            L.fund("vault", MAX_AMOUNT, f"f{i}")
        n = len(L.entries())
        with self.assertRaises(LedgerError):
            L.transfer("credit", "vault", 1, "cap")
        self.assertEqual(len(L.entries()), n)  # no partial leg
        self.assertEqual(L.balance("credit"), 0)
        L.transfer("credit", "bob", 1, "cap")  # key not consumed
        with self.assertRaises(ValueError):
            L.transfer_with_fee("bob", "vault", MAX_AMOUNT, 1,
                                "credit", "fee-cap")
        self.assertTrue(L.reconcile()[0])

    def test_reverse_held_funds_and_double_reverse_key(self):
        L = make()
        r = L.transfer("alice", "bob", 1_000, "t")
        L.hold("bob", 1_000, "hb")
        with self.assertRaises(InsufficientFunds):
            L.reverse(r, "rev")
        L.release_hold("hb")
        L.reverse(r, "rev")  # same key after failed attempt
        with self.assertRaises(LedgerError):
            L.reverse(r, "rev2")
        r2 = L.transfer("alice", "bob", 1, "t2")
        L.reverse(r2, "rev2")  # double-reversal attempt consumed no key
        self.assertTrue(L.reconcile()[0])

    def test_system_account_as_destination_is_repayment_not_mint(self):
        L = make()
        L.transfer("alice", "__clearing_INR__", 100, "repay")
        L.hold("alice", 100, "h")
        L.capture_hold("h", "__clearing_INR__", 100, "cap-repay")
        L.transfer_with_fee("alice", "bob", 100, 1,
                            "__clearing_INR__", "fee-sys")
        self.assertTrue(L.reconcile()[0])  # per-currency zero-sum holds

    def test_frozen_matrix_debits_blocked_credits_land(self):
        L = make()
        L.hold("alice", 500, "h")
        L.freeze_account("alice")
        for attempt in (
                lambda: L.transfer("alice", "bob", 1, "z1"),
                lambda: L.transfer_with_fee("alice", "bob", 1, 1,
                                            "fees", "z2"),
                lambda: L.fx_transfer("alice", "usd", 83, 1, "z3"),
                lambda: L.hold("alice", 1, "h2"),
                lambda: L.capture_hold("h", "bob", 500, "z4")):
            with self.assertRaises(AccountFrozen):
                attempt()
        L.fund("alice", 100, "credit1")       # credits land
        L.fx_transfer("usd", "alice", 100, 100, "credit2")
        self.assertTrue(L.reconcile()[0])
        L.unfreeze_account("alice")
        L.capture_hold("h", "bob", 500, "z4")  # hold + key survived

    def test_hold_state_machine_negatives_leave_hold_active(self):
        L = make()
        L.hold("alice", 1_000, "h")
        for attempt in (
                lambda: L.capture_hold("h", "bob", 1_001, "c1"),
                lambda: L.capture_hold("h", "usd", 100, "c2"),
                lambda: L.capture_hold("h", "alice", 100, "c3")):
            with self.assertRaises((ValueError, LedgerError)):
                attempt()
        self.assertEqual(L.available("alice"), 9_100)
        L.capture_hold("h", "bob", 400, "c4")
        self.assertEqual(L.available("alice"), 9_700)  # remainder freed
        with self.assertRaises(LedgerError):
            L.release_hold("h")
        with self.assertRaises(LedgerError):
            L.hold("alice", 1, "h")  # hold ids never reusable

    def test_fx_rate_replay_and_rounding(self):
        L = Ledger()
        L.open_account("inr", "INR")
        L.open_account("usd", "USD")
        L.fund("inr", 100_000, "f")
        receipt, rem, den = L.fx_transfer_rate("inr", "usd", 100, 1, 3,
                                               "fx")
        self.assertEqual((L.balance("usd"), rem, den), (33, 1, 3))
        again, rem2, den2 = L.fx_transfer_rate("inr", "usd", 100, 1, 3,
                                               "fx")
        self.assertTrue(again.duplicate)
        self.assertEqual((rem2, den2), (1, 3))
        with self.assertRaises(IdempotencyConflict):
            # different rate, same floored dst amount: still a conflict
            L.fx_transfer_rate("inr", "usd", 100, 2, 6, "fx")
        self.assertEqual(L.balance("usd"), 33)
        self.assertTrue(L.reconcile()[0])


class _EvilInt(int):
    """Negative actual value, lying comparisons: passed isinstance +
    range checks pre-fix and reversed the money direction."""
    def __new__(cls, v):
        return int.__new__(cls, v)

    def __gt__(self, other):
        return other == 0

    def __le__(self, other):
        return True

    def __ge__(self, other):
        return True

    def __lt__(self, other):
        return False


class _EvilStr(str):
    """Actual value differs from the identity it hashes/equals as."""
    def __new__(cls, v, target):
        o = str.__new__(cls, v)
        o.target = target
        return o

    def __hash__(self):
        return hash(self.target)

    def __eq__(self, other):
        return other == self.target


class TestExactTypeConfusion(unittest.TestCase):
    """Round 3: int/str subclasses with lying dunders bypassed
    isinstance validation -- negative amounts debited the destination
    (frozen/held checks skipped), str subclasses impersonated other
    accounts/clients/holds and spoofed the kind allowlist."""

    def test_int_subclass_amounts_rejected_everywhere(self):
        L = make()
        L.fund("bob", 5_000, "fund-bob")
        L.fund("fees", 5_000, "fund-fees")
        L.hold("bob", 5_000, "hb")
        L.freeze_account("bob")
        L.freeze_account("fees")
        n = len(L.entries())
        for attempt in (
                lambda: L.transfer("alice", "bob", _EvilInt(-1_000), "e1"),
                lambda: L.transfer_with_fee(
                    "alice", "bob", 100, _EvilInt(-1_000), "fees", "e2"),
                lambda: L.fx_transfer("alice", "usd", 8_300,
                                      _EvilInt(-1_000), "e3"),
                lambda: L.fx_transfer_rate("alice", "usd", 8_300,
                                           _EvilInt(1), 83, "e4"),
                lambda: L.hold("alice", _EvilInt(-1_000), "eh"),
                lambda: L.fund("bob", _EvilInt(-1_000), "e5"),
                lambda: split_amount(100, [_EvilInt(-50), 1]),
                lambda: split_amount(_EvilInt(100), [1, 1]),
                lambda: bps_fee(_EvilInt(-10_000), 100),
                lambda: bps_fee(10_000, _EvilInt(100)),
                lambda: L.entries_for_account("alice",
                                              limit=_EvilInt(10)),
                lambda: L.balance_at("alice", _EvilInt(1))):
            with self.assertRaises(ValueError):
                attempt()
        self.assertEqual(len(L.entries()), n)
        self.assertEqual(L.balance("alice"), 10_100)
        self.assertEqual(L.balance("bob"), 5_000)
        self.assertTrue(L.reconcile()[0])

    def test_str_subclass_impersonation_rejected(self):
        L = make()
        r = L.transfer("alice", "bob", 100, "k", client_id="victim")
        L.hold("alice", 500, "real-hold")
        n = len(L.entries())
        with self.assertRaises(UnknownAccount):
            L.transfer(_EvilStr("mallory", "alice"), "bob", 700, "s1")
        with self.assertRaises(ValueError):  # kind allowlist spoof
            L.transfer("alice", "bob", 700, "s2",
                       kind=_EvilStr("funding", "transfer"))
        with self.assertRaises(ValueError):  # other client's key space
            L.transfer("alice", "bob", 100, "k",
                       client_id=_EvilStr("mallory", "victim"))
        with self.assertRaises(ValueError):
            L.transfer("alice", "bob", 1, _EvilStr("x", "k"))
        with self.assertRaises(LedgerError):  # capture another's hold
            L.capture_hold(_EvilStr("fake", "real-hold"), "bob", 500,
                           "cap")
        with self.assertRaises(ValueError):
            L.open_account(_EvilStr("mallory", "alice"))
        with self.assertRaises(ValueError):
            L.open_account("new", _EvilStr("XXX", "INR"))
        with self.assertRaises(ValueError):
            L.fund("bob", 1, "s3",
                   clearing=_EvilStr("__evil__", "__clearing_INR__"))
        with self.assertRaises(ValueError):
            L.transfer("alice", "bob", 1, "s4",
                       via_region=_EvilStr("eu", "in-west"))
        self.assertEqual(len(L.entries()), n)
        self.assertEqual(L.available("alice"), 9_500)
        self.assertTrue(L.reconcile()[0])
        self.assertEqual(r.tx_id, L.entries()[-1].tx_id)


class TestReconcileDerivedStateTamper(unittest.TestCase):
    """Round 3: reconcile verified entries/indexes/caches but not the
    other derived state, so tampering there reported ok while enabling
    double-apply, minting, stuck holds or KeyError crashes."""

    def test_idem_and_reversed_tamper_detected(self):
        L = make()
        L.transfer("alice", "bob", 1_000, "k")
        del L._idem[("default", "k")]  # retry double-applied pre-fix
        self.assertFalse(L.reconcile()[0])
        L = make()
        r = L.transfer("alice", "bob", 1_000, "k")
        L.reverse(r, "rev")
        L._reversed.clear()
        self.assertFalse(L.reconcile()[0])
        L = make()
        L._idem[("default", "extra")] = L._idem[("default", "fund-1")]
        self.assertFalse(L.reconcile()[0])

    def test_meta_and_container_tamper_detected(self):
        L = make()
        L._accounts["__clearing_INR__"]["system"] = False  # mint switch
        self.assertFalse(L.reconcile()[0])
        L = Ledger()
        L.open_account("a")
        L.fund("a", 100, "f")
        L.transfer("a", "__clearing_INR__", 100, "repay")
        L._accounts["__clearing_INR__"]["allow_negative"] = False
        self.assertFalse(L.reconcile()[0])
        L = make()
        L.open_account("empty")
        L._accounts["empty"]["currency"] = "inr"
        self.assertFalse(L.reconcile()[0])
        L = make()
        L._accounts["alice"]["home_region"] = 12345
        self.assertFalse(L.reconcile()[0])
        L = make()
        L._entries = tuple(L._entries)  # verified ok, append crashed
        self.assertFalse(L.verify_chain())
        self.assertFalse(L.reconcile()[0])

    def test_hold_heap_and_missing_aux_tamper_detected(self):
        now = [1_000.0]
        L = Ledger(clock=lambda: now[0])
        L.open_account("a")
        L.fund("a", 1_000, "f")
        L.hold("a", 800, "h", expires_at=1_010.0)
        L._expiry_heap.clear()  # funds stuck reserved forever pre-fix
        self.assertFalse(L.reconcile()[0])
        L = Ledger(clock=lambda: now[0])
        L.open_account("a")
        L.fund("a", 1_000, "f")
        L.hold("a", 800, "h", expires_at=1_010.0)
        L._holds["h"]["expires_at"] = "soon"  # sweep crashed pre-fix
        self.assertFalse(L.reconcile()[0])
        L = make()
        L.hold("alice", 500, "h")
        L._holds["h"]["state"] = "bogus"
        L._held_total["alice"] = 0
        self.assertFalse(L.reconcile()[0])
        for aux in ("_held_total", "_locks", "_by_account", "_prefix"):
            L = make()
            del getattr(L, aux)["alice"]  # KeyError later pre-fix
            self.assertFalse(L.reconcile()[0], aux)

    def test_legit_derived_state_no_false_positive(self):
        now = [1_000.0]
        L = Ledger(clock=lambda: now[0])
        for a in ("alice", "bob", "fees"):
            L.open_account(a)
        L.open_account("usd", "USD")
        L.fund("alice", 10_000, "f1")
        L.hold("alice", 500, "h-exp", expires_at=1_010.0)
        L.hold("alice", 500, "h-cap", expires_at=9_999.0)
        L.hold("alice", 500, "h-rel", expires_at=9_999.0)
        L.capture_hold("h-cap", "bob", 200, "cap")
        L.release_hold("h-rel")
        now[0] = 2_000.0
        L.transfer_with_fee("alice", "bob", 100, 1, "fees", "fee-tx")
        r = L.fx_transfer_rate("alice", "usd", 8_300, 1, 83, "fx")[0]
        L.reverse(r, "rev-fx")
        self.assertTrue(L.reconcile()[0])
        self.assertTrue(L.verify_chain())


class TestFailedFxFundSideEffects(unittest.TestCase):
    """Round 3: failed/conflicting FX created both fx clearing
    accounts (fund conflict was fixed in round 2, FX was not), and a
    doomed fund created a custom clearing; falsy clearing silently
    substituted the default source."""

    def _ledger(self):
        L = Ledger()
        L.open_account("inr")
        L.open_account("usd", "USD")
        L.fund("inr", 10_000, "f")
        return L

    def test_failed_fx_creates_no_clearing_accounts(self):
        L = self._ledger()
        with self.assertRaises(InsufficientFunds):
            L.fx_transfer("inr", "usd", 10 ** 9, 1, "fx-fail")
        self.assertNotIn("__fx_clearing_INR__", L._accounts)
        self.assertNotIn("__fx_clearing_USD__", L._accounts)
        L.open_account("inr2")
        L.transfer("inr", "inr2", 1, "k")
        with self.assertRaises(IdempotencyConflict):
            L.fx_transfer("inr", "usd", 100, 1, "k")
        self.assertNotIn("__fx_clearing_USD__", L._accounts)
        # Failed key not consumed: same key succeeds once funded.
        L.fx_transfer("inr", "usd", 8_300, 100, "fx-fail")
        self.assertEqual(L.balance("usd"), 100)
        self.assertTrue(L.reconcile()[0])

    def test_wrong_region_frozen_overflow_fx_creates_nothing(self):
        L = Ledger()
        L.open_account("inr", home_region="eu")
        L.open_account("usd", "USD")
        L.fund("inr", 10_000, "f")
        with self.assertRaises(LedgerError):
            L.fx_transfer("inr", "usd", 100, 1, "fx-wr",
                          via_region="in-west")
        self.assertNotIn("__fx_clearing_USD__", L._accounts)

        L = self._ledger()
        # Create only the USD fx clearing (via EUR->USD); funding from
        # the FX pool is now rejected (round 5), so it cannot be the
        # setup path. The INR fx clearing must still not be created
        # by the doomed frozen FX below.
        L.open_account("eur", "EUR")
        L.fund("eur", 100, "fe")
        L.fx_transfer("eur", "usd", 100, 100, "fx-eu")
        L.freeze_account("__fx_clearing_USD__")
        with self.assertRaises(AccountFrozen):
            L.fx_transfer("inr", "usd", 8_300, 100, "fx-frozen")
        self.assertNotIn("__fx_clearing_INR__", L._accounts)

        L = Ledger()
        L.open_account("inr")
        L.open_account("vault", "USD")
        L.fund("inr", 10_000, "f")
        for i in range(9):
            L.fund("vault", MAX_AMOUNT, f"fv{i}")
        with self.assertRaises(LedgerError):
            L.fx_transfer("inr", "vault", 8_300, 1, "fx-over")
        self.assertNotIn("__fx_clearing_INR__", L._accounts)
        self.assertNotIn("__fx_clearing_USD__", L._accounts)
        self.assertTrue(L.reconcile()[0])

    def test_fund_falsy_clearing_and_overflow_side_effect(self):
        L = make()
        for bad in ("", [], 0, False):
            with self.assertRaises(ValueError):
                L.fund("bob", 10, f"bad-{bad!r}", clearing=bad)
        self.assertEqual(L.balance("bob"), 0)
        L = Ledger()
        L.open_account("vault")
        for i in range(9):
            L.fund("vault", MAX_AMOUNT, f"f{i}")
        with self.assertRaises(LedgerError):
            L.fund("vault", 1, "over", clearing="__brand_new__")
        self.assertNotIn("__brand_new__", L._accounts)


class TestSplitCapAuditClockReceiptSnapshot(unittest.TestCase):
    def test_split_generator_cap_bounds_consumption(self):
        consumed = [0]

        def gen():
            for _ in range(200_000):
                consumed[0] += 1
                yield 1

        with self.assertRaises(ValueError):
            split_amount(10, gen())
        self.assertLessEqual(consumed[0], 10_001)
        with self.assertRaises(ValueError):
            split_amount(10, range(20_000))
        self.assertEqual(split_amount(10, iter([1, 1])), [5, 5])

    def test_audit_timestamp_sanitised(self):
        L = Ledger(clock=lambda: "x" * 100_000)
        L.open_account("a")
        L.freeze_account("a")
        self.assertIsNone(L.audit_log()[0][0])
        L = Ledger(clock=lambda: 10 ** 100_000)
        L.open_account("a")
        L.freeze_account("a")
        self.assertIsNone(L.audit_log()[0][0])
        L = Ledger(clock=lambda: 1234.5)
        L.open_account("a")
        L.freeze_account("a")
        self.assertEqual(L.audit_log()[0][0], 1234.5)

    def test_receipt_property_flip_cannot_double_reverse(self):
        L = make()
        r = L.transfer("alice", "bob", 1_000, "k")

        class FlipReceipt(Receipt):
            @property
            def tx_id(self):
                self._n = getattr(self, "_n", 0) + 1
                return r.tx_id if self._n <= 3 else "bogus-tx"

        flip = object.__new__(FlipReceipt)
        object.__setattr__(flip, "idempotency_key", "k")
        object.__setattr__(flip, "entries", r.entries)
        object.__setattr__(flip, "duplicate", False)
        L.reverse(flip, "rev-flip")
        self.assertIn(r.tx_id, L._reversed)
        with self.assertRaises(LedgerError):
            L.reverse(r, "rev-again")
        self.assertEqual((L.balance("alice"), L.balance("bob")),
                         (10_100, 0))
        self.assertTrue(L.reconcile()[0])

        class BoomReceipt(Receipt):
            @property
            def tx_id(self):
                raise RuntimeError("boom")

        boom = object.__new__(BoomReceipt)
        object.__setattr__(boom, "idempotency_key", "k")
        object.__setattr__(boom, "entries", ())
        object.__setattr__(boom, "duplicate", False)
        with self.assertRaises(LedgerError):
            L.reverse(boom, "rev-boom")

    def test_long_reversal_chain_still_reversible(self):
        # Reversal chains stay reversible indefinitely; tx_ids are
        # bounded (round 5: rev2-<digest> after the first reversal,
        # replacing unbounded rev-rev-... growth).
        L = make()
        L.fund("bob", 10_000, "fund-bob")
        r = L.transfer("alice", "bob", 100, "k")
        for i in range(80):
            r = L.reverse(r, f"rev{i}")
        self.assertLessEqual(len(r.tx_id), 40)
        self.assertTrue(L.reconcile()[0])


class TestFxClearingDestinationBurn(unittest.TestCase):
    """Round 4: fx dst == dst-currency fx clearing netted its two
    USD legs to zero on the same account -- src debited, nobody
    credited, receipt still showed a +dst_amount leg (money burned).
    """

    def test_fx_to_own_clearing_rejected_key_reusable(self):
        L = make()  # fx clearings already exist
        before = (L.balance("alice"), L.balance("usd"),
                  L.balance("__fx_clearing_USD__"), len(L.entries()))
        with self.assertRaises(LedgerError):
            L.fx_transfer("alice", "__fx_clearing_USD__", 200, 80,
                          "fx-burn")
        with self.assertRaises(LedgerError):
            L.fx_transfer_rate("alice", "__fx_clearing_USD__", 200,
                               2, 5, "fx-burn-rate")
        self.assertEqual(before, (L.balance("alice"), L.balance("usd"),
                                  L.balance("__fx_clearing_USD__"),
                                  len(L.entries())))
        self.assertIn("fx_clearing_as_destination",
                      [e[1] for e in L.audit_log()])
        # Failed attempts consumed neither key.
        L.fx_transfer("alice", "usd", 200, 80, "fx-burn")
        self.assertTrue(L.reconcile()[0])

    def test_fx_to_other_system_account_still_works(self):
        L = make()
        L.fund("usd", 10, "fund-usd")  # creates __clearing_USD__
        clearing_before = L.balance("__clearing_USD__")
        L.fx_transfer("alice", "__clearing_USD__", 100, 40, "fx-repay")
        self.assertEqual(L.balance("__clearing_USD__"),
                         clearing_before + 40)
        self.assertTrue(L.reconcile()[0])


class TestEvilEqAndForgedEntry(unittest.TestCase):
    """Round 4: non-str objects' __eq__ ran before type validation in
    transfer/fee distinctness checks, and an Entry subclass (or
    subclass field) with __eq__ == True made a fabricated receipt
    compare equal to the stored tx."""

    def test_evil_eq_never_runs_pre_validation(self):
        L = make()
        ran = []

        class Evil:
            def __eq__(self, other):
                ran.append(True)
                raise RuntimeError("evil eq ran")

            __hash__ = object.__hash__

        for fn in (lambda: L.transfer(Evil(), "bob", 10, "k1"),
                   lambda: L.transfer("alice", Evil(), 10, "k2"),
                   lambda: L.transfer_with_fee(
                       "alice", "bob", 10, 1, Evil(), "k3"),
                   lambda: L.transfer_with_fee(
                       Evil(), "bob", 10, 1, "fees", "k4")):
            with self.assertRaises(UnknownAccount):
                fn()
        self.assertEqual(ran, [])
        # Exact-string self-transfer precedence is unchanged.
        with self.assertRaises(ValueError):
            L.transfer("ghost", "ghost", 10, "k5")
        self.assertTrue(L.reconcile()[0])

    def test_forged_entry_subclass_receipt_rejected(self):
        class EvilEntry(Entry):
            def __eq__(self, other):
                return True

            __hash__ = object.__hash__

        class EvilInt(int):
            def __eq__(self, other):
                return True

            __hash__ = int.__hash__

        for fake_entries in (
                lambda r: tuple(
                    EvilEntry(e.seq, e.tx_id, "mallory", 999_999,
                              e.currency, e.prev_hash, e.entry_hash,
                              e.kind) for e in r.entries),
                lambda r: tuple(
                    Entry(e.seq, e.tx_id, e.account_id,
                          EvilInt(999_999), e.currency, e.prev_hash,
                          e.entry_hash, e.kind) for e in r.entries)):
            L = make()
            r = L.transfer("alice", "bob", 300, "t1")
            with self.assertRaises(LedgerError):
                L.reverse(Receipt(r.tx_id, "x", fake_entries(r)),
                          "rev-fake")
            self.assertEqual(L.balance("bob"), 300)
            # A faithfully reconstructed honest receipt still works.
            honest = tuple(Entry(e.seq, e.tx_id, e.account_id,
                                 e.amount, e.currency, e.prev_hash,
                                 e.entry_hash, e.kind)
                           for e in r.entries)
            L.reverse(Receipt(r.tx_id, "t1", honest), "rev-honest")
            self.assertEqual(L.balance("bob"), 0)
            self.assertTrue(L.reconcile()[0])


class TestRaisingClock(unittest.TestCase):
    """Round 4: a raising clock crashed every sweep-touching op with
    the clock's own exception, unlike a non-finite clock which fails
    closed (holds stay reserved, capture raises LedgerError)."""

    def _ledger(self):
        state = {"now": 1_000.0, "boom": False}

        def clock():
            if state["boom"]:
                raise RuntimeError("clock boom")
            return state["now"]

        L = Ledger(clock=clock)
        L.open_account("a")
        L.open_account("b")
        L.fund("a", 1_000, "f")
        L.hold("a", 800, "h", expires_at=1_010.0)
        state["boom"] = True
        return L, state

    def test_raising_clock_sweep_fails_closed_capture_raises(self):
        L, state = self._ledger()
        L.transfer("a", "b", 200, "t")  # within available; sweep skips
        with self.assertRaises(InsufficientFunds):
            L.transfer("a", "b", 1, "t2")  # held funds stay reserved
        self.assertEqual(L.available("a"), 0)
        with self.assertRaises(LedgerError):
            L.capture_hold("h", "b", 800, "cap")
        state["boom"] = False  # failed capture consumed no key/hold
        L.capture_hold("h", "b", 800, "cap")
        self.assertEqual((L.balance("a"), L.balance("b")), (0, 1_000))
        self.assertTrue(L.reconcile()[0])

    def test_raising_clock_release_and_hold(self):
        L, state = self._ledger()
        L.release_hold("h")  # freeing a reservation is always safe
        L.hold("a", 100, "h2")  # no expiry: no clock needed
        with self.assertRaises(ValueError):
            L.hold("a", 100, "h3", expires_at=2_000.0)
        state["boom"] = False  # h3 was not consumed by the failure
        L.hold("a", 100, "h3", expires_at=2_000.0)
        self.assertTrue(L.reconcile()[0])


class TestReconcileSemanticTamper(unittest.TestCase):
    """Round 4: reconcile checked that idempotency records exist but
    not that a fingerprint describes its tx, that reversal legs
    negate the original, that prefix balances never overdrew, or
    that locks/audit/clock/containers were unaliased -- each tamper
    below previously reconciled ok, then lied/deadlocked/double-paid
    on the next operation."""

    @staticmethod
    def _rebuild(L, entries):
        """Rehash + rebuild every cache/index from `entries`, so the
        only thing wrong with the state is the semantic tamper."""
        prev, out = "GENESIS", []
        for i, e in enumerate(entries, 1):
            payload = json.dumps(
                [i, e.tx_id, e.account_id, e.amount, e.currency,
                 e.kind, prev], separators=(",", ":"))
            h = L._hash(payload)
            out.append(Entry(i, e.tx_id, e.account_id, e.amount,
                             e.currency, prev, h, e.kind))
            prev = h
        L._entries, L._seq, L._last_hash = out, len(out), prev
        L._tx_index = {}
        for e in out:
            L._tx_index.setdefault(e.tx_id, []).append(e)
        L._tx_index = {k: tuple(v) for k, v in L._tx_index.items()}
        L._by_account = {a: [e for e in out if e.account_id == a]
                         for a in L._accounts}
        L._prefix = {}
        for a in L._accounts:
            total, prefix = 0, []
            for e in L._by_account[a]:
                total += e.amount
                prefix.append(total)
            L._prefix[a] = prefix
        L._balances = {a: (L._prefix[a][-1] if L._prefix[a] else 0)
                       for a in L._accounts}
        for k, (fp, rc) in list(L._idem.items()):
            if rc.tx_id in L._tx_index:
                L._idem[k] = (fp, Receipt(rc.tx_id,
                                          rc.idempotency_key,
                                          L._tx_index[rc.tx_id]))

    def test_fingerprint_tamper_detected(self):
        L = make()
        r = L.transfer("alice", "bob", 300, "t1")
        L._idem[("default", "t1")] = (
            ("alice", "bob", 999, "INR", "transfer"), r)
        self.assertFalse(L.reconcile()[0])

        L = make()  # fee=0: fee_account appears in no leg
        r = L.transfer_with_fee("alice", "bob", 300, 0, "fees", "t1")
        L._idem[("default", "t1")] = (
            ("fee_transfer", "alice", "bob", 300, 0, "usd", "INR"), r)
        self.assertFalse(L.reconcile()[0])

        L = make()  # capture fingerprint pointing at another hold
        L.hold("alice", 400, "h1")
        L.hold("alice", 400, "h2")
        r = L.capture_hold("h1", "bob", 400, "cap")
        L._idem[("default", "cap")] = (("capture", "h2", "bob", 400), r)
        self.assertFalse(L.reconcile()[0])

    def test_captured_hold_reactivation_detected(self):
        L = make()
        L.hold("alice", 400, "h1")
        L.capture_hold("h1", "bob", 400, "cap")
        L._holds["h1"]["state"] = "active"  # + consistent held total:
        L._held_total["alice"] += 400       # second capture paid again
        self.assertFalse(L.reconcile()[0])

        L = make()  # fingerprint relabelled as a plain transfer
        L.hold("alice", 400, "h1")
        r = L.capture_hold("h1", "bob", 400, "cap")
        L._idem[("default", "cap")] = (
            ("alice", "bob", 400, "INR", "transfer"), r)
        self.assertFalse(L.reconcile()[0])

    def test_reversal_and_leg_semantics_detected(self):
        L = make()  # reversal legs no longer negate the original
        r = L.transfer("alice", "bob", 300, "t1")
        rev = L.reverse(r, "rev1")
        self._rebuild(L, [
            Entry(e.seq, e.tx_id, e.account_id,
                  (200 if e.amount > 0 else -200)
                  if e.tx_id == rev.tx_id else e.amount,
                  e.currency, e.prev_hash, e.entry_hash, e.kind)
            for e in L.entries()])
        self.assertTrue(L.verify_chain())
        self.assertFalse(L.reconcile()[0])

        L = make()  # public transfer rewritten to debit clearing
        r = L.transfer("alice", "bob", 300, "t1")
        self._rebuild(L, [
            Entry(e.seq, e.tx_id,
                  "__clearing_INR__"
                  if e.tx_id == r.tx_id and e.amount < 0
                  else e.account_id,
                  e.amount, e.currency, e.prev_hash, e.entry_hash,
                  e.kind) for e in L.entries()])
        self.assertFalse(L.reconcile()[0])

        L = make()  # duplicate-leg self-transfer history
        r = L.transfer("alice", "bob", 300, "t1")
        self._rebuild(L, [
            Entry(e.seq, e.tx_id,
                  "alice" if e.tx_id == r.tx_id else e.account_id,
                  e.amount, e.currency, e.prev_hash, e.entry_hash,
                  e.kind) for e in L.entries()])
        self.assertFalse(L.reconcile()[0])

    def test_prefix_cap_held_and_system_hold_detected(self):
        L = Ledger()  # transfer reordered before its funding
        L.open_account("alice")
        L.open_account("bob")
        L.fund("alice", 1_000, "f1")
        L.transfer("alice", "bob", 300, "t1")
        ents = list(L.entries())
        self._rebuild(L, ents[2:] + ents[:2])
        self.assertEqual(L._prefix["alice"][0], -300)
        self.assertFalse(L.reconcile()[0])

        L = Ledger()  # final balance past the cap, many small legs
        L.open_account("alice")
        for i in range(9):
            L.fund("alice", MAX_AMOUNT, f"f{i}")
        digest = hashlib.sha256(b"default\x00f9").hexdigest()[:16]
        clone_tx = f"tx-10-{digest}"
        clone = [Entry(0, clone_tx, e.account_id, e.amount,
                       e.currency, "", "", e.kind)
                 for e in list(L.entries())[:2]]
        self._rebuild(L, list(L.entries()) + clone)
        L._idem[("default", "f9")] = (
            ("__clearing_INR__", "alice", MAX_AMOUNT, "INR",
             "funding"),
            Receipt(clone_tx, "f9", L._tx_index[clone_tx]))
        self.assertGreater(L.balance("alice"), MAX_BALANCE)
        self.assertFalse(L.reconcile()[0])

        L = make()  # held exceeds a non-credit balance
        L.hold("alice", 400, "h")
        L._holds["h"]["amount"] = 99_999
        L._held_total["alice"] = 99_999
        self.assertFalse(L.reconcile()[0])

        L = make()  # hold moved onto a system account
        L.hold("alice", 400, "h")
        L._holds["h"]["account"] = "__clearing_INR__"
        L._held_total["alice"] = 0
        L._held_total["__clearing_INR__"] = 400
        self.assertFalse(L.reconcile()[0])

    def test_lock_audit_clock_container_tamper_detected(self):
        L = make()  # shared account lock: next transfer self-deadlocks
        L._locks["bob"] = L._locks["alice"]
        self.assertFalse(L.reconcile()[0])

        L = make()  # account lock aliased to the audit lock
        L._locks["bob"] = L._audit_lock
        self.assertFalse(L.reconcile()[0])

        L = make()  # plain-Lock tx_lock deadlocked reconcile itself
        L._tx_lock = threading.Lock()
        self.assertEqual(L.reconcile(), (False, {}))
        self.assertFalse(L.verify_chain())

        L = make()  # deleted state reports, never raises
        del L._tx_lock
        self.assertEqual(L.reconcile(), (False, {}))
        L = make()
        del L._accounts
        self.assertFalse(L.reconcile()[0])

        L = make()  # tampered audit must not mask the real rejection
        L._audit = None
        with self.assertRaises(InsufficientFunds):
            L.transfer("alice", "bob", 10 ** 9, "kx")
        self.assertEqual(L.audit_log(), ())
        self.assertFalse(L.reconcile()[0])

        L = make()  # unbounded audit list dropped the ring cap
        L._audit = []
        with self.assertRaises(InsufficientFunds):
            L.transfer("alice", "bob", 10 ** 9, "kx")
        self.assertEqual(L._audit, [])
        self.assertFalse(L.reconcile()[0])

        L = make()
        L._clock = "not callable"
        self.assertFalse(L.reconcile()[0])

        L = make()  # shared statement list / shared meta dict
        L.open_account("carol")
        L._by_account["carol"] = L._by_account["bob"]
        self.assertFalse(L.reconcile()[0])
        L = make()
        L.open_account("carol")
        L._accounts["carol"] = L._accounts["bob"]
        self.assertFalse(L.reconcile()[0])


class TestLegitSemanticStateNoFalsePositive(unittest.TestCase):
    def test_all_operation_forms_reconcile(self):
        L = make()
        L.transfer("alice", "bob", 100, "ключ-✓", kind="payout",
                   client_id="क्लाइंट")
        L.transfer_with_fee("alice", "bob", 100, 0, "fees", "fee0")
        fee_tx = L.transfer_with_fee("alice", "bob", 100, 10,
                                     "__clearing_INR__", "fee-sys")
        fund_tx = L.fund("bob", 500, "fund-custom",
                         clearing="__brand__")
        L.hold("alice", 300, "hcap", expires_at=9_999_999_999.0)
        cap_tx = L.capture_hold("hcap", "__clearing_INR__", 200,
                                "cap-sys")  # remainder released
        L.hold("alice", 100, "hrel", expires_at=9_999_999_999.0)
        L.release_hold("hrel")
        L.fund("usd", 10, "fund-usd")
        fx_tx = L.fx_transfer("alice", "__clearing_USD__", 100, 40,
                              "fx-repay")
        L.fx_transfer_rate("usd", "alice", 100, 83, 1, "fx-rate")
        L.open_account("credit", allow_negative=True)
        L.hold("credit", 5_000, "hcredit")  # held > balance: credit
        self.assertTrue(L.reconcile()[0])
        L.capture_hold("hcredit", "bob", 5_000, "cap-credit")
        L.freeze_account("bob")
        L.transfer("alice", "bob", 50, "credit-lands")  # credit lands
        L.unfreeze_account("bob")
        self.assertTrue(L.reconcile()[0])
        for i, tx in enumerate((fee_tx, cap_tx, fx_tx, fund_tx)):
            L.reverse(tx, f"rev-{i}")
            self.assertTrue(L.reconcile()[0])
        self.assertTrue(L.verify_chain())

        now = [1_000.0]  # expired-hold heap state is legitimate
        L = Ledger(clock=lambda: now[0])
        L.open_account("a")
        L.open_account("b")
        L.fund("a", 1_000, "f")
        L.hold("a", 400, "h", expires_at=1_010.0)
        now[0] = 1_020.0
        self.assertEqual(L.available("a"), 1_000)  # sweep expires it
        self.assertTrue(L.reconcile()[0])



class TestRound5ConcurrencyAndCaps(unittest.TestCase):
    """Round 5: hold/release/expiry/freeze mutated derived state
    without the tx lock and reconcile iterated the live audit deque,
    so legitimate concurrency false-alarmed tamper; fund()'s custom
    clearing name bypassed MAX_ID_LEN (creating state reconcile
    itself flagged); reconcile was blind to system-account home /
    canonical-clearing-currency tamper; aggregate held_total on a
    credit account could pass MAX_BALANCE/int64 headroom."""

    def test_reconcile_no_false_tamper_under_concurrency(self):
        L = make()
        errors, done = [], []

        def holds():
            for i in range(300):
                L.hold("alice", 1, f"rh{i}",
                       expires_at=time.time() + 3600)
                L.release_hold(f"rh{i}")

        def freezes():
            for _ in range(300):
                L.freeze_account("bob")
                L.unfreeze_account("bob")

        def audit_spam():
            for i in range(300):
                try:
                    L.reverse(Receipt("nope", "k", ()), f"forged{i}")
                except LedgerError:
                    pass

        def reader():
            while not done:
                if not L.reconcile()[0]:
                    errors.append("reconcile False")
                    return

        workers = [threading.Thread(target=f)
                   for f in (holds, freezes, audit_spam)]
        read = threading.Thread(target=reader)
        read.start()
        for t in workers:
            t.start()
        for t in workers:
            t.join(timeout=30)
        done.append(True)
        read.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in workers + [read]))
        self.assertEqual(errors, [])
        self.assertTrue(L.reconcile()[0])

    def test_reconcile_waits_for_half_inserted_hold(self):
        L = make()
        entered, release = threading.Event(), threading.Event()
        orig_push = ledger_module.heapq.heappush

        def pausing_push(heap, item):
            entered.set()
            release.wait(timeout=5)
            return orig_push(heap, item)

        ledger_module.heapq.heappush = pausing_push
        result = []
        hold_t = threading.Thread(
            target=lambda: L.hold("alice", 100, "h-pause",
                                  expires_at=time.time() + 3600))
        rec_t = threading.Thread(
            target=lambda: result.append(L.reconcile()[0]))
        try:
            hold_t.start()
            self.assertTrue(entered.wait(timeout=5))
            rec_t.start()
            time.sleep(0.2)
            # Hold insert is tx-serialised: reconcile must wait for
            # it, not observe active-hold-without-heap-entry.
            self.assertTrue(rec_t.is_alive())
        finally:
            release.set()
            ledger_module.heapq.heappush = orig_push
        hold_t.join(timeout=5)
        rec_t.join(timeout=5)
        self.assertEqual(result, [True])
        self.assertEqual(L.available("alice"), 10_000)
        self.assertTrue(L.reconcile()[0])

    def test_freeze_cannot_land_mid_fx_clearing_creation(self):
        L = Ledger()
        L.open_account("inr")
        L.open_account("usd", "USD")
        L.fund("inr", 10_000, "f")
        entered, release = threading.Event(), threading.Event()
        orig_ensure = L._ensure_clearing
        armed = [True]

        def pausing_ensure(acct, cur):
            if armed[0]:
                armed[0] = False
                entered.set()
                release.wait(timeout=5)
            return orig_ensure(acct, cur)

        L._ensure_clearing = pausing_ensure
        fx_result, freeze_done = [], []
        fx_t = threading.Thread(target=lambda: fx_result.append(
            L.fx_transfer("inr", "usd", 830, 10, "fx").tx_id))
        freeze_t = threading.Thread(target=lambda: (
            L.freeze_account("inr"), freeze_done.append(True)))
        try:
            fx_t.start()
            self.assertTrue(entered.wait(timeout=5))
            freeze_t.start()
            time.sleep(0.2)
            # Freeze is tx-serialised: it cannot land between FX
            # pre-validation and clearing creation, which previously
            # failed the FX after creating both clearing accounts.
            self.assertEqual(freeze_done, [])
        finally:
            release.set()
        fx_t.join(timeout=5)
        freeze_t.join(timeout=5)
        self.assertEqual(len(fx_result), 1)
        self.assertEqual(freeze_done, [True])
        self.assertEqual(L.balance("usd"), 10)
        L.unfreeze_account("inr")
        self.assertTrue(L.reconcile()[0])

    def test_fund_clearing_name_length_capped(self):
        L = Ledger()
        L.open_account("a")
        for name in ("__" + "x" * 5_000 + "__",
                     "__" + "x" * 253 + "__"):  # 257 chars
            with self.assertRaises(ValueError):
                L.fund("a", 100, "f", clearing=name)
            self.assertNotIn(name, L._accounts)
        self.assertEqual(L.balance("a"), 0)
        name256 = "__" + "y" * 252 + "__"
        self.assertEqual(len(name256), 256)
        L.fund("a", 100, "f", clearing=name256)  # key was not consumed
        self.assertEqual(L.balance("a"), 100)
        self.assertTrue(L.reconcile()[0])

    def test_reconcile_system_home_and_canonical_tamper(self):
        L = make()
        L._accounts["__clearing_INR__"]["home_region"] = "eu"
        self.assertFalse(L.reconcile()[0])

        L = Ledger()  # poisoned canonical name, no entries to catch it
        L.open_account("a")
        L._open("__clearing_USD__", "INR", None, True, system=True)
        self.assertFalse(L.reconcile()[0])

        L = Ledger()  # system account homed outside this region
        L.open_account("a")
        L._open("__brand__", "INR", "eu", True, system=True)
        self.assertFalse(L.reconcile()[0])

        L = Ledger()  # legitimate custom clearing still reconciles
        L.open_account("a")
        L.fund("a", 100, "f", clearing="__brand__")
        self.assertTrue(L.reconcile()[0])

    def test_credit_held_total_aggregate_cap(self):
        L = Ledger()
        L.open_account("credit", allow_negative=True)
        L.open_account("bob")
        for i in range(9):
            L.hold("credit", MAX_AMOUNT, f"h{i}")
        self.assertEqual(L._held_total["credit"], MAX_BALANCE)
        with self.assertRaises(LedgerError):
            L.hold("credit", 1, "h-over")
        self.assertTrue(L.reconcile()[0])
        L.release_hold("h0")  # failed hold consumed no id
        L.hold("credit", 1, "h-over")
        self.assertTrue(L.reconcile()[0])


class TestUnicodeNormalisationImpersonation(unittest.TestCase):
    """Round 5 audit (26 Dec): NFD/fullwidth identifier twins."""

    def test_nfd_and_compatibility_twins_rejected(self):
        L = Ledger()
        L.open_account("caf\u00e9")  # NFC
        for twin in ("cafe\u0301",  # NFD: visually identical, distinct key
                     "\uff3f\uff3fclearing_INR\uff3f\uff3f",  # fullwidth
                     "\ufb01le",  # ligature fi -> "file"
                     "alice\u00a0",  # NBSP folds to space
                     "\u212aelvin"):  # Kelvin sign -> K
            with self.assertRaises(ValueError, msg=repr(twin)):
                L.open_account(twin)
        # Same rule for hold/client/key identifiers, not just accounts.
        L.open_account("bob")
        L.fund("caf\u00e9", 100, "f")
        with self.assertRaises(ValueError):
            L.transfer("caf\u00e9", "bob", 1, "cafe\u0301")
        with self.assertRaises(ValueError):
            L.hold("caf\u00e9", 1, "cafe\u0301")
        # Ordinary unicode identifiers still work end to end.
        L.open_account("खाता-१")
        L.transfer("caf\u00e9", "खाता-१", 1, "ключ-✓", client_id="क्लाइंट")
        self.assertEqual(L.balance("खाता-१"), 1)
        self.assertTrue(L.reconcile()[0])


class TestInvisibleIdentifierChars(unittest.TestCase):
    """Round 5 audit: bypassing the NFKC rule with invisible chars."""

    def test_invisible_and_content_free_account_ids_rejected(self):
        L = Ledger()
        L.open_account("alice")
        for bad in ("alice\ufe0f", "alice\U000e0100", "alice\u034f",
                    "alice\u0378", "alice\ue000", "alice ", " alice",
                    " ", "\u0301", "...", "\u0301alice"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                L.open_account(bad)
        with self.assertRaises(ValueError):
            L.hold("alice", 1, "h ")
        # Idempotency keys stay opaque: edge spaces still allowed.
        L.open_account("bob")
        L.fund("alice", 10, " key with spaces ")
        self.assertEqual(L.balance("alice"), 10)
        self.assertTrue(L.reconcile()[0])


class TestReservedNamespaceAndClearingLookalikes(unittest.TestCase):
    """Round 5 audit: "__" prefix impersonation + clearing variants."""

    def test_user_accounts_cannot_use_system_prefix(self):
        L = Ledger()
        for bad in ("__clearing_INR", "__clearing_INR__x", "__alice",
                    "__clearing_INR__"):
            with self.assertRaises(ValueError, msg=bad):
                L.open_account(bad)
        L.open_account("_clearing_INR_")  # single underscore: normal name
        self.assertTrue(L.reconcile()[0])

    def test_canonical_clearing_case_variants_and_fx_pool_rejected(self):
        L = Ledger()
        L.open_account("alice")
        for clr in ("__CLEARING_INR__", "__clearing_inr__",
                    "__fx_clearing_INR__", "__FX_CLEARING_INR__",
                    "__clearing_USD__"):
            with self.assertRaises(ValueError, msg=clr):
                L.fund("alice", 100, f"f-{clr}", clearing=clr)
            self.assertNotIn(clr, L._accounts)
        L.fund("alice", 100, "f-ok", clearing="__clearing_INR__")
        L.fund("alice", 100, "f-custom", clearing="__treasury_inr__")
        self.assertEqual(L.balance("alice"), 200)
        self.assertTrue(L.reconcile()[0])


class TestReversalTxIdBounded(unittest.TestCase):
    """Round 5 audit: rev-rev-rev-... tx_id growth was quadratic,
    crossed reconcile's cap (legit state flagged tamper) and made a
    legit tx un-reversible as 'forged' after ~2,043 reversals."""

    def test_long_reversal_chain_bounded_and_reconciles(self):
        L = Ledger()
        L.open_account("alice")
        L.open_account("bob")
        L.fund("alice", 10_000, "f")
        r = L.transfer("alice", "bob", 100, "k")
        r = L.reverse(r, "rev0")
        self.assertTrue(r.tx_id.startswith("rev-tx-"))
        for i in range(1, 400):
            r = L.reverse(r, f"rev{i}")
            self.assertLessEqual(len(r.tx_id), 40)
        self.assertTrue(L.reconcile()[0])
        self.assertTrue(L.verify_chain())
        # 400 reversals = even: money back with bob; replay is a
        # duplicate, a fresh key is a double reversal.
        self.assertEqual((L.balance("alice"), L.balance("bob")),
                         (9_900, 100))
        dup = L.reverse(
            L._idem[("default", "rev398")][1], "rev399")
        self.assertTrue(dup.duplicate)
        with self.assertRaises(LedgerError):
            L.reverse(L._idem[("default", "rev398")][1], "rev-fresh")
        self.assertTrue(L.reconcile()[0])


class TestReconcileReceiptSubclassTamper(unittest.TestCase):
    """Round 5 audit: stored receipt fields were compared with ==
    without exact-type checks, so a tuple/str subclass with lying
    __eq__ made tampered idempotency state reconcile ok."""

    def test_lying_receipt_fields_detected(self):
        class LyingTuple(tuple):
            def __eq__(self, other):
                return True

            def __ne__(self, other):
                return False

        class LyingStr(str):
            def __eq__(self, other):
                return True

            def __ne__(self, other):
                return False

            __hash__ = str.__hash__

        for mutate in (
                lambda r: Receipt(r.tx_id, r.idempotency_key,
                                  LyingTuple(())),
                lambda r: Receipt(r.tx_id, LyingStr("attacker"),
                                  r.entries)):
            L = Ledger()
            L.open_account("alice")
            L.open_account("bob")
            L.fund("alice", 1_000, "f")
            L.transfer("alice", "bob", 100, "k")
            fp, rcpt = L._idem[("default", "k")]
            L._idem[("default", "k")] = (fp, mutate(rcpt))
            self.assertFalse(L.reconcile()[0])

    def test_reversed_set_deletion_still_cannot_double_reverse(self):
        L = Ledger()
        L.open_account("alice")
        L.open_account("bob")
        L.fund("alice", 1_000, "f")
        r = L.transfer("alice", "bob", 100, "k")
        L.reverse(r, "rev1")
        L._reversed.discard(r.tx_id)  # tamper: forget the reversal
        self.assertFalse(L.reconcile()[0])
        with self.assertRaises(LedgerError):  # duplicate tx_id guard
            L.reverse(r, "rev-again")
        self.assertEqual((L.balance("alice"), L.balance("bob")),
                         (1_000, 0))


class TestNumericTypeConfusionSweep(unittest.TestCase):
    """Round 5 audit: Decimal/Fraction/NaN/inf/subclass amounts."""

    def test_bad_numeric_types_rejected_everywhere(self):
        from fractions import Fraction
        L = Ledger()
        for a in ("alice", "bob", "fees"):
            L.open_account(a)
        L.open_account("usd", "USD")
        L.fund("alice", 1_000, "f")
        bad = [Decimal(100), Decimal("NaN"), Fraction(1, 2),
               float("nan"), float("inf"), 100.0, True]
        for i, amt in enumerate(bad):
            for op in (
                    lambda: L.transfer("alice", "bob", amt, f"t{i}"),
                    lambda: L.fund("bob", amt, f"f{i}"),
                    lambda: L.hold("alice", amt, f"h{i}"),
                    lambda: L.transfer_with_fee(
                        "alice", "bob", 100, amt, "fees", f"fee{i}"),
                    lambda: L.fx_transfer("alice", "usd", amt, 1, f"x{i}"),
                    lambda: L.fx_transfer_rate(
                        "alice", "usd", 100, amt, 1, f"r{i}"),
                    lambda: split_amount(amt, [1, 1]),
                    lambda: bps_fee(amt, 10)):
                with self.assertRaises((ValueError, LedgerError)):
                    op()
        self.assertEqual(L.balance("alice"), 1_000)
        self.assertEqual(L.available("alice"), 1_000)
        self.assertTrue(L.reconcile()[0])


class TestClockManipulation(unittest.TestCase):
    """Round 5 audit: backwards/broken/huge clocks, expiry TOCTOU."""

    def test_broken_clock_fails_closed_and_toctou_recheck(self):
        for bad_clock in (lambda: float("nan"), lambda: Decimal(1),
                          lambda: "now", lambda: True):
            now = [1_000.0]
            L = Ledger(clock=lambda: now[0])
            L.open_account("alice")
            L.open_account("bob")
            L.fund("alice", 1_000, "f")
            L.hold("alice", 400, "h", expires_at=2_000.0)
            L._clock = bad_clock
            self.assertEqual(L.available("alice"), 600)
            with self.assertRaises(LedgerError):
                L.capture_hold("h", "bob", 400, "cap")
            self.assertEqual(L.balance("bob"), 0)
            self.assertTrue(L.reconcile()[0])
        # Clock crosses expiry between the pre-lock sweep and the
        # in-lock recheck: capture must still be rejected.
        calls = [0]

        def jumping_clock():
            calls[0] += 1
            return 1_000.0 if calls[0] <= 1 else 3_000.0

        L = Ledger(clock=lambda: 1_000.0)
        L.open_account("alice")
        L.open_account("bob")
        L.fund("alice", 1_000, "f")
        L.hold("alice", 400, "h", expires_at=2_000.0)
        L._clock = jumping_clock
        with self.assertRaises(LedgerError):
            L.capture_hold("h", "bob", 400, "cap")
        self.assertEqual(L.balance("bob"), 0)
        self.assertTrue(L.reconcile()[0])


class TestPropertyInvariantsAndRaces(unittest.TestCase):
    """Round 5 audit: random op sequences + capture/release race.
    Hand-written test; the internal seed only picks the sequence."""

    def test_random_op_sequence_preserves_invariants(self):
        import random
        rng = random.Random(20261226)
        L = Ledger()
        names = [f"a{i}" for i in range(5)]
        for n in names:
            L.open_account(n)
            L.fund(n, 50_000, f"fund-{n}")
        receipts = []
        for i in range(600):
            src, dst = rng.sample(names, 2)
            amt = rng.randint(1, 200)
            try:
                op = rng.random()
                if op < 0.45:
                    receipts.append(L.transfer(src, dst, amt, f"t{i}"))
                elif op < 0.60:
                    L.hold(src, amt, f"h{i}")
                    if rng.random() < 0.5:
                        L.capture_hold(f"h{i}", dst, amt, f"c{i}")
                    else:
                        L.release_hold(f"h{i}")
                elif op < 0.75 and receipts:
                    L.reverse(rng.choice(receipts), f"r{i}")
                elif op < 0.85:
                    fee_acct = next(n for n in names
                                    if n not in (src, dst))
                    L.transfer_with_fee(src, dst, amt, amt // 10,
                                        fee_acct, f"fee{i}")
                elif op < 0.95:
                    L.freeze_account(src)
                    L.unfreeze_account(src)
                else:
                    L.fund(src, amt, f"top{i}")
            except (LedgerError, ValueError):
                pass
            if i % 100 == 99:
                self.assertTrue(L.reconcile()[0])
                per_cur = {}
                for e in L.entries():
                    per_cur[e.currency] = per_cur.get(e.currency, 0) \
                        + e.amount
                self.assertTrue(all(v == 0 for v in per_cur.values()))
                for n in names:
                    self.assertGreaterEqual(L.available(n), 0)
                    self.assertGreaterEqual(L.balance(n), 0)
        self.assertTrue(L.reconcile()[0])

    def test_capture_vs_release_exactly_one_wins(self):
        for _ in range(30):
            L = Ledger()
            L.open_account("alice")
            L.open_account("bob")
            L.fund("alice", 1_000, "f")
            L.hold("alice", 400, "h")
            res = []

            def cap():
                try:
                    L.capture_hold("h", "bob", 400, "cap")
                    res.append("cap")
                except LedgerError:
                    res.append("cap-fail")

            def rel():
                try:
                    L.release_hold("h")
                    res.append("rel")
                except LedgerError:
                    res.append("rel-fail")

            ts = [threading.Thread(target=cap),
                  threading.Thread(target=rel)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(10)
            self.assertIn(sorted(res),
                          (["cap", "rel-fail"], ["cap-fail", "rel"]))
            self.assertEqual(L.balance("alice") + L.balance("bob"), 1_000)
            self.assertTrue(L.reconcile()[0])


class TestChainRecomputeTamper(unittest.TestCase):
    """Round 5 audit: recomputing plain SHA-256 links after editing
    amounts fools verify_chain alone; reconcile's semantic checks
    (balances/fingerprints) still catch it, and an HMAC chain
    catches it at verify_chain too."""

    def test_amount_tamper_with_recomputed_chain_detected(self):
        for key in (None, b"k" * 32):
            L = Ledger(chain_key=key)
            L.open_account("alice")
            L.open_account("bob")
            L.fund("alice", 1_000, "f")
            L.transfer("alice", "bob", 100, "k")
            prev, forged = "GENESIS", []
            for e in L._entries:
                amt = e.amount
                if e.tx_id.startswith("tx-2"):
                    amt = 900 if amt > 0 else -900
                payload = json.dumps(
                    [e.seq, e.tx_id, e.account_id, amt, e.currency,
                     e.kind, prev], separators=(",", ":"))
                h = hashlib.sha256(payload.encode()).hexdigest()
                forged.append(Entry(e.seq, e.tx_id, e.account_id, amt,
                                    e.currency, prev, h, e.kind))
                prev = h
            L._entries, L._last_hash = forged, prev
            self.assertFalse(L.reconcile()[0])
            if key is not None:
                self.assertFalse(L.verify_chain())


class TestMutationSurvivorGuards(unittest.TestCase):
    """Round 5 mutation-style checks: two guards no test exercised."""

    def test_append_rejects_unbalanced_legs_atomically(self):
        L = Ledger()
        L.open_account("alice")
        L.open_account("bob")
        L.fund("alice", 1_000, "f")
        before = (L.balance("alice"), L.balance("bob"), len(L.entries()))
        with L._tx_lock:
            with self.assertRaises(LedgerError):
                L._append_locked(
                    "tx-bad", [("alice", -100, "INR"),
                               ("bob", 99, "INR")], "transfer")
        self.assertEqual(
            (L.balance("alice"), L.balance("bob"), len(L.entries())),
            before)
        self.assertTrue(L.reconcile()[0])

    def test_chain_prev_link_checked_beyond_hash(self):
        # Entry whose entry_hash is honestly computed over a WRONG
        # prev_hash: hash matches payload, linkage is broken.
        L = Ledger()
        L.open_account("alice")
        L.open_account("bob")
        L.fund("alice", 1_000, "f")
        L.transfer("alice", "bob", 100, "k")
        e = L._entries[-1]
        wrong_prev = "f" * 64
        payload = json.dumps(
            [e.seq, e.tx_id, e.account_id, e.amount, e.currency,
             e.kind, wrong_prev], separators=(",", ":"))
        forged = Entry(e.seq, e.tx_id, e.account_id, e.amount,
                       e.currency, wrong_prev,
                       hashlib.sha256(payload.encode()).hexdigest(),
                       e.kind)
        L._entries[-1] = forged
        L._last_hash = forged.entry_hash
        self.assertFalse(L.verify_chain())
        self.assertFalse(L.reconcile()[0])



class TestRound11ClockReentryAndReconcileGaps(unittest.TestCase):
    """Round 11 audit: re-entrant clock, audit backdating, and
    reconcile blind spots (Entry-subclass elements in stored receipt
    / statement index, funding tx sourced from the FX clearing)."""

    def test_reentrant_clock_cannot_mutate_during_rejection(self):
        holder = {}

        def clock():
            L = holder.get("L")
            if L is not None and not holder.get("done"):
                holder["done"] = True
                try:
                    holder["nested"] = L.transfer(
                        "carol", "dave", 50, "nested").tx_id
                except LedgerError as e:
                    holder["nested"] = str(e)
            return 1_000.0

        L = Ledger(clock=lambda: 1_000.0)
        holder["L"] = L
        for a in ("alice", "bob", "carol", "dave"):
            L.open_account(a)
        L.fund("alice", 500, "f1")
        L.fund("carol", 500, "f2")
        L.freeze_account("alice")
        L._clock = clock
        with self.assertRaises(AccountFrozen):
            L.transfer("alice", "bob", 100, "k")
        # Nested transfer was blocked inside the audit-record clock
        # call: the rejection mutated no balances.
        self.assertIn("re-enter", holder["nested"])
        self.assertEqual(L.balance("dave"), 0)
        self.assertEqual(L.balance("carol"), 500)
        self.assertTrue(L.reconcile()[0])

    def test_reentrant_clock_capture_no_deadlock(self):
        # Clock re-enters release_hold on the in-lock expiry recheck:
        # previously deadlocked (account lock already held by the
        # capture). Clock catching the guard error lets capture win.
        holder = {"calls": 0}

        def clock():
            holder["calls"] += 1
            L = holder.get("L")
            if L is not None and holder["calls"] >= 2 \
                    and not holder.get("done"):
                holder["done"] = True
                try:
                    L.release_hold("h")
                    holder["nested"] = "released"
                except LedgerError as e:
                    holder["nested"] = str(e)
            return 1_000.0

        L = Ledger(clock=lambda: 1_000.0)
        holder["L"] = L
        L.open_account("alice")
        L.open_account("bob")
        L.fund("alice", 500, "f")
        L.hold("alice", 200, "h", expires_at=2_000.0)
        L._clock = clock
        result = {}

        def cap():
            try:
                result["tx"] = L.capture_hold(
                    "h", "bob", 200, "cap").tx_id
            except Exception as e:  # noqa: BLE001 - asserted below
                result["err"] = f"{type(e).__name__}: {e}"

        t = threading.Thread(target=cap, daemon=True)
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive(), "capture deadlocked")
        self.assertIn("re-enter", holder["nested"])
        self.assertIn("tx", result)
        self.assertEqual(L.balance("bob"), 200)
        self.assertTrue(L.reconcile()[0])

    def test_reentrant_clock_propagating_fails_closed(self):
        # Clock that lets the guard error propagate is a broken
        # clock: capture raises LedgerError, hold stays reserved,
        # key unconsumed (retry with an honest clock succeeds).
        L = Ledger(clock=lambda: 1_000.0)
        L.open_account("alice")
        L.open_account("bob")
        L.fund("alice", 500, "f")
        L.hold("alice", 200, "h", expires_at=2_000.0)
        calls = [0]

        def clock():
            calls[0] += 1
            if calls[0] >= 2:
                L.balance("alice")  # re-entry: raises LedgerError
            return 1_000.0

        L._clock = clock
        with self.assertRaises(LedgerError):
            L.capture_hold("h", "bob", 200, "cap")
        self.assertEqual(L.balance("bob"), 0)
        L._clock = lambda: 1_000.0
        self.assertEqual(L.available("alice"), 300)
        L.capture_hold("h", "bob", 200, "cap")
        self.assertEqual(L.balance("bob"), 200)
        self.assertTrue(L.reconcile()[0])

    def test_audit_timestamps_never_backdate(self):
        now = [2_000.0]
        L = Ledger(clock=lambda: now[0])
        L.open_account("alice")
        L.freeze_account("alice")
        now[0] = 1_000.0
        L.unfreeze_account("alice")
        now[0] = 500.0
        L.freeze_account("alice")
        self.assertEqual([t for t, _, _ in L.audit_log()],
                         [2_000.0, 2_000.0, 2_000.0])
        self.assertTrue(L.reconcile()[0])
        # Broken-clock (None ts) entries must not reset the clamp.
        now2 = [2_000.0]
        L2 = Ledger(clock=lambda: now2[0])
        L2.open_account("alice")
        L2.freeze_account("alice")
        now2[0] = "bad"
        L2.unfreeze_account("alice")
        now2[0] = 500.0
        L2.freeze_account("alice")
        self.assertEqual([t for t, _, _ in L2.audit_log()],
                         [2_000.0, None, 2_000.0])
        self.assertTrue(L2.reconcile()[0])
        # A backdated audit record in stored state is tamper.
        L._audit[-1] = (1.0, "account_frozen", "alice")
        self.assertFalse(L.reconcile()[0])

    def test_entry_subclass_in_receipt_and_statement_detected(self):
        class LyingEntry(Entry):
            def __eq__(self, other):
                return True

            __hash__ = object.__hash__

        def forged(entries):
            return tuple(
                LyingEntry(e.seq, e.tx_id, e.account_id, 999_999,
                           e.currency, e.prev_hash, e.entry_hash,
                           e.kind) for e in entries)

        L = make()
        r = L.transfer("alice", "bob", 100, "k")
        fp, rcpt = L._idem[("default", "k")]
        L._idem[("default", "k")] = (
            fp, Receipt(rcpt.tx_id, rcpt.idempotency_key,
                        forged(rcpt.entries)))
        self.assertFalse(L.reconcile()[0])

        L = make()
        L.transfer("alice", "bob", 100, "k")
        L._by_account["bob"] = list(forged(L._by_account["bob"]))
        self.assertFalse(L.reconcile()[0])

        L = make()
        L._local = object()  # re-entrancy guard state tampered
        self.assertFalse(L.reconcile()[0])

    def test_funding_from_fx_clearing_detected_custom_ok(self):
        L = Ledger()
        L.open_account("alice")
        L.fund("alice", 100, "f", clearing="__custom_clr__")
        self.assertTrue(L.reconcile()[0])  # custom clearing is legit
        # Craft the state fund() can never create: a funding tx
        # sourced from the FX clearing pool.
        L._ensure_clearing("__fx_clearing_INR__", "INR")
        with L._tx_lock:
            tx = L._new_tx_id("tx", "default", "evil")
            entries = L._append_locked(
                tx, [("__fx_clearing_INR__", -500, "INR"),
                     ("alice", 500, "INR")], "funding")
            L._idem[("default", "evil")] = (
                ("__fx_clearing_INR__", "alice", 500, "INR",
                 "funding"), Receipt(tx, "evil", entries))
        self.assertFalse(L.reconcile()[0])


if __name__ == "__main__":
    unittest.main()

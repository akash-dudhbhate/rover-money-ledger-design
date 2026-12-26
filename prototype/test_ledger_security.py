"""Hand-written security / rounding / DSA tests for the hardened ledger.

Each test pins a real failure mode found in audit: forged-receipt
reversal minting money, reversal overdraft, fund() draining a user
account, reserved-account squatting, kind spoofing, unbounded inputs,
cross-client idempotency squatting, FX dust/rounding, hold expiry and
capture, freeze, statement/balance-at-seq indexes, HMAC chain.
"""
import hashlib
import json
import random
import threading
import unittest

from ledger import (
    AUDIT_CAP, MAX_AMOUNT, AccountFrozen, Entry, InsufficientFunds,
    IdempotencyConflict, Ledger, LedgerError, Receipt, bps_fee,
    split_amount,
)


def make():
    L = Ledger()
    for a in ("alice", "bob", "carol", "fees"):
        L.open_account(a)
    L.fund("alice", 10_000, "fund-1")
    return L


class TestForgedReversal(unittest.TestCase):
    def test_forged_receipt_cannot_steal(self):
        L = make()
        forged = Receipt("tx-forged", "k", (
            Entry(99, "tx-forged", "alice", 100_000, "INR", "x", "y"),
            Entry(100, "tx-forged", "bob", -100_000, "INR", "x", "y")))
        with self.assertRaises(LedgerError):
            L.reverse(forged, "rev")
        self.assertEqual((L.balance("alice"), L.balance("bob")), (10_000, 0))
        self.assertIn("forged_receipt", [e[1] for e in L.audit_log()])

    def test_altered_receipt_rejected(self):
        L = make()
        r = L.transfer("alice", "bob", 100, "t")
        bad_entry = Entry(r.entries[0].seq, r.tx_id, "alice", -999_999,
                          "INR", r.entries[0].prev_hash,
                          r.entries[0].entry_hash, "transfer")
        with self.assertRaises(LedgerError):
            L.reverse(Receipt(r.tx_id, "t", (bad_entry, r.entries[1])), "rev")
        self.assertEqual(L.balance("bob"), 100)

    def test_receipt_from_other_ledger_rejected(self):
        L, other = make(), make()
        r = other.transfer("alice", "bob", 100, "t")
        with self.assertRaises(LedgerError):
            L.reverse(r, "rev")

    def test_reversal_cannot_overdraw_and_key_survives(self):
        L = make()
        r = L.transfer("alice", "bob", 10_000, "t")
        L.transfer("bob", "carol", 10_000, "t2")
        with self.assertRaises(InsufficientFunds):
            L.reverse(r, "rev")
        self.assertEqual(L.balance("bob"), 0)  # never negative
        L.fund("bob", 10_000, "topup")
        L.reverse(r, "rev")  # same key: failed attempt did not consume it
        self.assertEqual((L.balance("alice"), L.balance("bob")), (10_000, 0))
        self.assertTrue(L.reconcile()[0])


class TestSystemAccountsAndKinds(unittest.TestCase):
    def test_fund_cannot_drain_user_account(self):
        L = make()
        with self.assertRaises(ValueError):
            L.fund("bob", 10_000, "f2", clearing="alice")
        self.assertEqual(L.balance("alice"), 10_000)

    def test_reserved_account_cannot_be_preopened(self):
        L = Ledger()
        for name in ("__clearing_INR__", "__fx_clearing_USD__", "__clr__"):
            with self.assertRaises(ValueError):
                L.open_account(name)

    def test_multi_currency_default_funding(self):
        L = Ledger()
        L.open_account("inr", "INR")
        L.open_account("usd", "USD")
        L.fund("inr", 100, "f1")
        L.fund("usd", 200, "f2")
        self.assertEqual(L.balance("__clearing_INR__"), -100)
        self.assertEqual(L.balance("__clearing_USD__"), -200)
        self.assertTrue(L.reconcile()[0])

    def test_kind_spoofing_rejected(self):
        L = make()
        for kind in ("funding", "reversal", "fx:1/1", "", "TRANSFER"):
            with self.assertRaises(ValueError):
                L.transfer("alice", "bob", 1, f"k-{kind}", kind=kind)

    def test_input_caps(self):
        L = make()
        with self.assertRaises(ValueError):
            L.transfer("alice", "bob", MAX_AMOUNT + 1, "big")
        with self.assertRaises(ValueError):
            L.transfer("alice", "bob", 1, "k" * 513)
        with self.assertRaises(ValueError):
            L.open_account("x" * 257)
        with self.assertRaises(ValueError):
            L.open_account("bad\x00id")
        with self.assertRaises(ValueError):
            L.open_account("euro", "€UR")  # non-ASCII currency
        with self.assertRaises(ValueError):
            L.open_account("a2", "INR", allow_negative="yes")

    def test_max_amount_boundary_and_balance_cap(self):
        L = Ledger()
        L.open_account("a")
        L.open_account("b")
        L.fund("a", MAX_AMOUNT, "f")
        L.transfer("a", "b", MAX_AMOUNT, "t")
        self.assertEqual(L.balance("b"), MAX_AMOUNT)
        for i in range(8):
            L.fund("b", MAX_AMOUNT, f"f{i}")
        self.assertEqual(L.balance("b"), 9 * MAX_AMOUNT)
        with self.assertRaises(LedgerError):  # int64 headroom cap
            L.fund("b", MAX_AMOUNT, "one-too-many")
        self.assertTrue(L.reconcile()[0])


class TestClientScopedIdempotency(unittest.TestCase):
    def test_same_key_different_clients_independent(self):
        L = make()
        L.fund("carol", 10_000, "fund-2")
        r1 = L.transfer("alice", "bob", 100, "shared", client_id="client-a")
        r2 = L.transfer("carol", "bob", 200, "shared", client_id="client-b")
        self.assertFalse(r2.duplicate)
        self.assertNotEqual(r1.tx_id, r2.tx_id)
        self.assertEqual(L.balance("bob"), 300)

    def test_same_client_conflict_still_conflicts(self):
        L = make()
        L.transfer("alice", "bob", 100, "k", client_id="client-a")
        with self.assertRaises(IdempotencyConflict):
            L.transfer("alice", "bob", 101, "k", client_id="client-a")


class TestFreeze(unittest.TestCase):
    def test_freeze_blocks_debits_credits_land(self):
        L = make()
        L.freeze_account("alice")
        with self.assertRaises(AccountFrozen):
            L.transfer("alice", "bob", 1, "t")
        with self.assertRaises(AccountFrozen):
            L.hold("alice", 1, "h")
        L.fund("alice", 500, "f2")  # credit still lands
        self.assertEqual(L.balance("alice"), 10_500)
        L.unfreeze_account("alice")
        L.transfer("alice", "bob", 500, "t2")
        self.assertEqual(L.balance("bob"), 500)

    def test_freeze_blocks_reversal_debit(self):
        L = make()
        r = L.transfer("alice", "bob", 100, "t")
        L.freeze_account("bob")
        with self.assertRaises(AccountFrozen):
            L.reverse(r, "rev")


class TestHoldsExpiryCapture(unittest.TestCase):
    def test_hold_expiry_with_fake_clock(self):
        now = [1_000.0]
        L = Ledger(clock=lambda: now[0])
        L.open_account("a")
        L.open_account("b")
        L.fund("a", 1_000, "f")
        L.hold("a", 800, "h", expires_at=1_100.0)
        self.assertEqual(L.available("a"), 200)
        now[0] = 1_101.0
        self.assertEqual(L.available("a"), 1_000)  # expired, freed
        with self.assertRaises(LedgerError):
            L.release_hold("h")
        L.transfer("a", "b", 1_000, "t")
        self.assertTrue(L.reconcile()[0])

    def test_capture_partial_releases_remainder_idempotent(self):
        L = make()
        L.hold("alice", 8_000, "h")
        r = L.capture_hold("h", "bob", 3_000, "cap")
        self.assertEqual((L.balance("alice"), L.balance("bob")), (7_000, 3_000))
        self.assertEqual(L.available("alice"), 7_000)  # remainder freed
        r2 = L.capture_hold("h", "bob", 3_000, "cap")
        self.assertTrue(r2.duplicate)
        self.assertEqual(r.tx_id, r2.tx_id)
        with self.assertRaises(LedgerError):
            L.capture_hold("h", "bob", 1, "cap2")

    def test_capture_over_held_rejected(self):
        L = make()
        L.hold("alice", 100, "h")
        with self.assertRaises(InsufficientFunds):
            L.capture_hold("h", "bob", 101, "cap")
        self.assertEqual(L.available("alice"), 9_900)

    def test_hold_wrong_region_rejected(self):
        L = Ledger(region="in-west")
        L.open_account("a", home_region="eu")
        L.fund("a", 100, "f")
        with self.assertRaises(LedgerError):
            L.hold("a", 10, "h", via_region="in-west")
        L.hold("a", 10, "h2", via_region="eu")


class TestFeesAndRounding(unittest.TestCase):
    def test_transfer_with_fee_atomic(self):
        L = make()
        r = L.transfer_with_fee("alice", "bob", 1_000, 25, "fees", "t")
        self.assertEqual(len(r.entries), 3)
        self.assertEqual((L.balance("alice"), L.balance("bob"),
                          L.balance("fees")), (8_975, 1_000, 25))
        self.assertTrue(L.reconcile()[0])
        self.assertTrue(L.transfer_with_fee(
            "alice", "bob", 1_000, 25, "fees", "t").duplicate)

    def test_fee_counts_toward_insufficient(self):
        L = make()
        with self.assertRaises(InsufficientFunds):
            L.transfer_with_fee("alice", "bob", 10_000, 1, "fees", "t")
        self.assertEqual(L.balance("bob"), 0)

    def test_split_amount_exact(self):
        self.assertEqual(split_amount(100, [1, 1, 1]), [34, 33, 33])
        self.assertEqual(split_amount(101, [1, 1, 1]), [34, 34, 33])
        self.assertEqual(split_amount(1_000, [70, 20, 10]), [700, 200, 100])
        self.assertEqual(split_amount(5, [1, 0, 1]), [3, 0, 2])
        self.assertEqual(split_amount(0, [1, 2]), [0, 0])
        rng = random.Random(7)
        for _ in range(500):
            total = rng.randint(0, 10 ** 12)
            weights = [rng.randint(0, 1000) for _ in range(rng.randint(1, 9))]
            if not any(weights):
                continue
            parts = split_amount(total, weights)
            self.assertEqual(sum(parts), total)
            self.assertTrue(all(p >= 0 for p in parts))
        with self.assertRaises(ValueError):
            split_amount(100, [0, 0])

    def test_bps_fee_rounding_modes(self):
        self.assertEqual(bps_fee(10_001, 100), 100)               # floor
        self.assertEqual(bps_fee(10_001, 100, "ceil"), 101)
        self.assertEqual(bps_fee(15_000, 100, "half_even"), 150)
        self.assertEqual(bps_fee(25_000, 100, "half_even"), 250)
        self.assertEqual(bps_fee(1_500, 100, "half_even"), 15)
        # exact .5 minor-unit cases: 50 bps of 100 = 0.5 -> 0 (even)
        self.assertEqual(bps_fee(100, 50, "half_even"), 0)
        self.assertEqual(bps_fee(300, 50, "half_even"), 2)  # 1.5 -> 2
        with self.assertRaises(ValueError):
            bps_fee(100, 10_001)


class TestFxRate(unittest.TestCase):
    def make_fx(self):
        L = Ledger()
        L.open_account("inr", "INR")
        L.open_account("usd", "USD")
        L.fund("inr", 830_100, "f")
        return L

    def test_fx_rate_floor_and_remainder(self):
        L = self.make_fx()
        # 83 INR = 1 USD: dst minor per src minor = 1/83
        receipt, rem, den = L.fx_transfer_rate(
            "inr", "usd", 830_001 - 1, 1, 83, "fx")
        self.assertEqual(L.balance("usd"), 10_000)
        self.assertEqual((rem, den), (0, 83))
        receipt, rem, den = L.fx_transfer_rate("inr", "usd", 100, 1, 83, "fx2")
        self.assertEqual(L.balance("usd"), 10_001)  # floor(100/83)=1
        self.assertEqual(rem, 17)                   # 17/83 minor stays
        self.assertTrue(L.reconcile()[0])

    def test_fx_dust_rejected_not_vanished(self):
        L = self.make_fx()
        with self.assertRaises(LedgerError):
            L.fx_transfer_rate("inr", "usd", 82, 1, 83, "fx")
        self.assertEqual(L.balance("inr"), 830_100)

    def test_fx_rate_caps_and_home_region(self):
        L = Ledger(region="in-west")
        L.open_account("inr", "INR", home_region="eu")
        L.open_account("usd", "USD")
        L.fund("inr", 10_000, "f")
        with self.assertRaises(ValueError):
            L.fx_transfer_rate("inr", "usd", 100, 0, 83, "fx")
        with self.assertRaises(LedgerError):
            L.fx_transfer("inr", "usd", 100, 1, "fx2", via_region="in-west")
        L.fx_transfer("inr", "usd", 830, 10, "fx3", via_region="eu")
        self.assertEqual(L.balance("usd"), 10)


class TestStatementIndex(unittest.TestCase):
    def test_pagination_and_balance_at(self):
        L = make()
        for i in range(10):
            L.transfer("alice", "bob", 100, f"t{i}")
        page1 = L.entries_for_account("bob", after_seq=0, limit=4)
        page2 = L.entries_for_account("bob", after_seq=page1[-1].seq, limit=4)
        page3 = L.entries_for_account("bob", after_seq=page2[-1].seq, limit=4)
        self.assertEqual([len(page1), len(page2), len(page3)], [4, 4, 2])
        seqs = [e.seq for e in page1 + page2 + page3]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(L.balance_at("bob", 0), 0)
        self.assertEqual(L.balance_at("bob", page1[-1].seq), 400)
        self.assertEqual(L.balance_at("bob", 10 ** 9), 1_000)
        with self.assertRaises(ValueError):
            L.entries_for_account("bob", limit=1001)


class TestChainAndAudit(unittest.TestCase):
    def test_hmac_chain_recomputed_plain_hash_fails(self):
        L = Ledger(chain_key=b"k" * 32)
        L.open_account("a")
        L.open_account("b")
        L.fund("a", 1_000, "f")
        L.transfer("a", "b", 100, "t")
        self.assertTrue(L.verify_chain())
        e = L._entries[-1]
        object.__setattr__(e, "amount", 999_999)
        # attacker recomputes a plain SHA-256 chain link: still fails,
        # because links are HMACs under a key they do not have
        payload = json.dumps([e.seq, e.tx_id, e.account_id, e.amount,
                              e.currency, e.kind, e.prev_hash],
                             separators=(",", ":"))
        object.__setattr__(
            e, "entry_hash", hashlib.sha256(payload.encode()).hexdigest())
        self.assertFalse(L.verify_chain())
        self.assertFalse(L.reconcile()[0])

    def test_short_chain_key_rejected(self):
        with self.assertRaises(ValueError):
            Ledger(chain_key=b"short")

    def test_audit_log_bounded_and_records_rejections(self):
        L = make()
        for i in range(5):
            with self.assertRaises(InsufficientFunds):
                L.transfer("bob", "alice", 1, f"x{i}")
        events = [e[1] for e in L.audit_log()]
        self.assertEqual(events.count("insufficient_funds"), 5)
        # The bound itself: flooding past the cap keeps the ring at
        # exactly AUDIT_CAP entries (oldest dropped), never unbounded.
        for _ in range(AUDIT_CAP + 100):
            L.freeze_account("bob")
            L.unfreeze_account("bob")
        log = L.audit_log()
        self.assertEqual(len(log), AUDIT_CAP)
        self.assertTrue(all(len(e[2]) <= 256 for e in log))

    def test_concurrent_reads_never_false_tamper(self):
        L = make()
        L.fund("bob", 10_000, "fund-2")
        stop = []

        def writer(a, b, p):
            for i in range(300):
                L.transfer(a, b, 1, f"{p}{i}")

        def reader():
            while not stop:
                assert L.verify_chain()
                assert L.reconcile()[0]

        ts = [threading.Thread(target=writer, args=("alice", "bob", "ab")),
              threading.Thread(target=writer, args=("bob", "alice", "ba")),
              threading.Thread(target=reader)]
        for t in ts:
            t.start()
        ts[0].join()
        ts[1].join()
        stop.append(True)
        ts[2].join(timeout=10)
        self.assertFalse(ts[2].is_alive())
        self.assertTrue(L.reconcile()[0])


if __name__ == "__main__":
    unittest.main()

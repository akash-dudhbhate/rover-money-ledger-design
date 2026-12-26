"""Option 4 ledger fuzz suite: >10,000 generated unittest methods.

Each generated case is its own unittest method (setattr on the TestCase
class below), seeded deterministically from BASE_SEED + case index, so a
failing case name (test_<index>_<category>_<n>) reproduces exactly.
Scope: ledger.py only -- transfer / fund / reverse / hold / release_hold /
fx_transfer / reconcile / verify_chain / idempotency / errors / small
concurrency. Stdlib only, small ledgers per case for speed.
"""
import itertools
import random
import threading
import unittest

from ledger import (
    Ledger, LedgerError, InsufficientFunds, IdempotencyConflict,
    WrongRegion, UnknownAccount,
)

BASE_SEED = 20261222
CURRENCIES = ["INR", "USD", "EUR", "GBP", "JPY", "AED", "SGD", "AUD", "CAD", "CHF"]
REGIONS = ["in-west", "eu", "us-east", "ap-south"]
BAD_AMOUNTS = [0, -1, -999, True, False, 1.0, 10.5, "100", None, b"100", [100]]


def assert_reconciled(tc, L):
    ok, rebuilt = L.reconcile()
    tc.assertTrue(ok)
    tc.assertTrue(L.verify_chain())
    entries = L.entries()
    tc.assertEqual([e.seq for e in entries], list(range(1, len(entries) + 1)))
    prev = "GENESIS"
    per_cur = {}
    for e in entries:
        tc.assertEqual(e.prev_hash, prev)
        tc.assertEqual(len(e.entry_hash), 64)
        int(e.entry_hash, 16)  # hex
        prev = e.entry_hash
        per_cur[e.currency] = per_cur.get(e.currency, 0) + e.amount
    tc.assertTrue(all(v == 0 for v in per_cur.values()))
    for acct, bal in rebuilt.items():
        tc.assertEqual(L.balance(acct), bal)


def funded(rng, amount=None, names=("alice", "bob", "carol", "dave")):
    L = Ledger()
    for n in names:
        L.open_account(n)
    amt = amount if amount is not None else rng.randint(1_000, 100_000)
    L.fund(names[0], amt, "fund-seed")
    return L, amt


# ---------------------------------------------------------------- transfer
def make_transfer(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 8
        if variant == 0:  # basic exact balances + receipt shape
            L, amt = funded(rng)
            x = rng.randint(1, amt)
            r = L.transfer("alice", "bob", x, f"k{seed}")
            self.assertFalse(r.duplicate)
            self.assertEqual([(e.account_id, e.amount) for e in r.entries],
                             [("alice", -x), ("bob", x)])
            self.assertTrue(all(e.kind == "transfer" and e.currency == "INR"
                                and e.tx_id == r.tx_id for e in r.entries))
            self.assertEqual((L.balance("alice"), L.balance("bob")), (amt - x, x))
        elif variant == 1:  # exact-balance drain, then 1 more fails atomically
            L, amt = funded(rng)
            L.transfer("alice", "bob", amt, "drain")
            self.assertEqual(L.balance("alice"), 0)
            n = len(L.entries())
            with self.assertRaises(InsufficientFunds):
                L.transfer("alice", "bob", 1, "one-more")
            self.assertEqual(len(L.entries()), n)
            self.assertEqual(L.balance("bob"), amt)
        elif variant == 2:  # chain of hops conserves total
            L, amt = funded(rng)
            x = rng.randint(1, amt)
            L.transfer("alice", "bob", x, "h1")
            y = rng.randint(1, x)
            L.transfer("bob", "carol", y, "h2")
            z = rng.randint(1, y)
            L.transfer("carol", "dave", z, "h3")
            self.assertEqual(L.balance("alice") + L.balance("bob")
                             + L.balance("carol") + L.balance("dave"), amt)
            self.assertEqual(L.balance("dave"), z)
        elif variant == 3:  # huge minor units stay exact (no float anywhere)
            big = rng.randint(10**15, 10**18)
            L, _ = funded(rng, amount=big)
            x = rng.randint(1, big)
            L.transfer("alice", "bob", x, "big")
            self.assertEqual(L.balance("alice"), big - x)
            self.assertEqual(L.balance("bob"), x)
        elif variant == 4:  # explicit currency, incl. lowercase normalisation
            cur = rng.choice(CURRENCIES)
            L = Ledger(); L.open_account("a", cur.lower()); L.open_account("b", cur)
            amt = rng.randint(100, 10_000)
            L.fund("a", amt, "f", clearing="__clr__")
            x = rng.randint(1, amt)
            r = L.transfer("a", "b", x, "t", currency=cur.lower())
            self.assertTrue(all(e.currency == cur for e in r.entries))
            self.assertEqual(L.balance("b"), x)
        elif variant == 5:  # custom kind is recorded; dst home region may differ
            L = Ledger(region="in-west")
            L.open_account("a"); L.open_account("b", home_region=rng.choice(REGIONS[1:]))
            amt = rng.randint(100, 10_000); L.fund("a", amt, "f")
            x = rng.randint(1, amt)
            r = L.transfer("a", "b", x, "t", kind="payout")
            self.assertTrue(all(e.kind == "payout" for e in r.entries))
            self.assertEqual(L.balance("b"), x)
        elif variant == 6:  # allow_negative (credit/clearing style) may overdraw
            L = Ledger(); L.open_account("credit", allow_negative=True); L.open_account("b")
            x = rng.randint(1, 1_000_000)
            L.transfer("credit", "b", x, "t")
            self.assertEqual((L.balance("credit"), L.balance("b")), (-x, x))
        else:  # many 1-unit transfers, seq/entry count exact
            L, amt = funded(rng, amount=rng.randint(50, 500))
            n = rng.randint(1, 40)
            for i in range(n):
                L.transfer("alice", "bob", 1, f"u{i}")
            self.assertEqual(L.balance("bob"), n)
            self.assertEqual(len(L.entries()), 2 + 2 * n)
        assert_reconciled(self, L)
    return test


# -------------------------------------------------------------------- fund
def make_fund(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 7
        if variant == 0:  # clearing auto-created, negative, balanced
            L = Ledger(); L.open_account("a")
            amt = rng.randint(1, 1_000_000)
            r = L.fund("a", amt, "f")
            self.assertEqual(L.balance("a"), amt)
            self.assertEqual(L.balance("__clearing_INR__"), -amt)
            self.assertTrue(all(e.kind == "funding" for e in r.entries))
        elif variant == 1:  # repeated funds accumulate on same clearing
            L = Ledger(); L.open_account("a"); L.open_account("b")
            x, y = rng.randint(1, 5000), rng.randint(1, 5000)
            L.fund("a", x, "f1"); L.fund("b", y, "f2"); L.fund("a", y, "f3")
            self.assertEqual((L.balance("a"), L.balance("b")), (x + y, y))
            self.assertEqual(L.balance("__clearing_INR__"), -(x + 2 * y))
        elif variant == 2:  # non-INR via explicit clearing account
            cur = rng.choice(CURRENCIES[1:])
            L = Ledger(); L.open_account("a", cur)
            amt = rng.randint(1, 100_000)
            L.fund("a", amt, "f", clearing=f"__clr_{cur}__")
            self.assertEqual(L.balance("a"), amt)
            self.assertEqual(L.balance(f"__clr_{cur}__"), -amt)
        elif variant == 3:  # per-currency default clearing: INR + USD both fund
            L = Ledger(); L.open_account("inr", "INR"); L.open_account("usd", "USD")
            x = rng.randint(1, 5000)
            L.fund("inr", x, "f1")
            L.fund("usd", 100, "f2")
            self.assertEqual(L.balance("usd"), 100)
            self.assertEqual(L.balance("__clearing_INR__"), -x)
            self.assertEqual(L.balance("__clearing_USD__"), -100)
        elif variant == 4:  # fund then spend exactly the funded amount
            L = Ledger(); L.open_account("a"); L.open_account("b")
            amt = rng.randint(1, 50_000)
            L.fund("a", amt, "f"); L.transfer("a", "b", amt, "t")
            self.assertEqual((L.balance("a"), L.balance("b")), (0, amt))
        elif variant == 5:  # dst home region elsewhere: clearing debit still local
            L = Ledger(region="in-west")
            L.open_account("a", home_region=rng.choice(REGIONS[1:]))
            amt = rng.randint(1, 10_000)
            L.fund("a", amt, "f")
            self.assertEqual(L.balance("a"), amt)
        else:  # huge fund exact
            L = Ledger(); L.open_account("a")
            amt = rng.randint(10**12, 10**17)
            L.fund("a", amt, "f")
            self.assertEqual(L.balance("a"), amt)
            self.assertEqual(L.balance("__clearing_INR__"), -amt)
        assert_reconciled(self, L)
    return test


# -------------------------------------------------------------- idempotency
def make_idempotency(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 8
        L, amt = funded(rng)
        x = rng.randint(1, amt)
        if variant == 0:  # retry storm: applied once, same receipt
            r1 = L.transfer("alice", "bob", x, "key")
            n = len(L.entries())
            for _ in range(rng.randint(2, 6)):
                r = L.transfer("alice", "bob", x, "key")
                self.assertTrue(r.duplicate)
                self.assertEqual((r.tx_id, r.entries), (r1.tx_id, r1.entries))
            self.assertEqual(len(L.entries()), n)
            self.assertEqual(L.balance("bob"), x)
        elif variant == 1:  # duplicate retry after balance drained still returns receipt
            r1 = L.transfer("alice", "bob", x, "key")
            if L.balance("alice"):
                L.transfer("alice", "carol", L.balance("alice"), "drain")
            r2 = L.transfer("alice", "bob", x, "key")
            self.assertTrue(r2.duplicate); self.assertEqual(r2.tx_id, r1.tx_id)
            self.assertEqual(L.balance("bob"), x)
        elif variant == 2:  # duplicate retry via wrong region still returns receipt
            L2 = Ledger(region="in-west")
            L2.open_account("a", home_region="eu"); L2.open_account("b")
            L2.fund("a", amt, "f")
            r1 = L2.transfer("a", "b", x, "key", via_region="eu")
            r2 = L2.transfer("a", "b", x, "key", via_region="us-east")
            self.assertTrue(r2.duplicate); self.assertEqual(r2.tx_id, r1.tx_id)
            L = L2
        elif variant == 3:  # fund retry applied once
            r1 = L.fund("bob", x, "fund-key")
            r2 = L.fund("bob", x, "fund-key")
            self.assertTrue(r2.duplicate); self.assertEqual(r2.tx_id, r1.tx_id)
            self.assertEqual(L.balance("bob"), x)
        elif variant == 4:  # failed attempt does not consume the key
            with self.assertRaises(InsufficientFunds):
                L.transfer("alice", "bob", amt + rng.randint(1, 999), "key")
            r = L.transfer("alice", "bob", x, "key")
            self.assertFalse(r.duplicate)
            self.assertEqual(L.balance("bob"), x)
        elif variant == 5:  # validation failure does not consume the key
            with self.assertRaises(ValueError):
                L.transfer("alice", "bob", 0, "key")
            r = L.transfer("alice", "bob", x, "key")
            self.assertFalse(r.duplicate)
            self.assertEqual(L.balance("bob"), x)
        elif variant == 6:  # same key on a different ledger is independent
            L.transfer("alice", "bob", x, "shared")
            other, _ = funded(rng, amount=amt)
            r = other.transfer("alice", "bob", x, "shared")
            self.assertFalse(r.duplicate)
            self.assertEqual(other.balance("bob"), x)
        else:  # exotic but valid keys: unicode / spaces / long
            key = rng.choice(["ключ-✓", " key with spaces ", "k" * 500, "🔑" * 20])
            r1 = L.transfer("alice", "bob", x, key)
            r2 = L.transfer("alice", "bob", x, key)
            self.assertTrue(r2.duplicate); self.assertEqual(r2.tx_id, r1.tx_id)
            self.assertEqual(L.balance("bob"), x)
        assert_reconciled(self, L)
    return test


def make_idempotency_conflict(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 7
        L, amt = funded(rng, amount=rng.randint(10_000, 100_000))
        x = rng.randint(100, 5_000)
        L.transfer("alice", "bob", x, "key")
        n, bal = len(L.entries()), L.balance("bob")
        with self.assertRaises(IdempotencyConflict):
            if variant == 0:
                L.transfer("alice", "bob", x + rng.randint(1, 99), "key")
            elif variant == 1:
                L.transfer("alice", "carol", x, "key")
            elif variant == 2:
                L.transfer("bob", "alice", x, "key")
            elif variant == 3:  # different kind, same everything else
                L.transfer("alice", "bob", x, "key", kind="payout")
            elif variant == 4:  # fund reusing a transfer key
                L.fund("bob", x, "key")
            elif variant == 5:  # reverse reusing a transfer key
                r = L.transfer("alice", "carol", 1, "other")
                L.reverse(r, "key")
            else:  # fx reusing a transfer key
                L.open_account("usd", "USD")
                L.fx_transfer("alice", "usd", x, 10, "key")
        # conflict is atomic: nothing appended for the conflicting call
        self.assertEqual(L.balance("bob"), bal)
        if variant != 5:
            self.assertEqual(len(L.entries()), n)
        assert_reconciled(self, L)
    return test


# ------------------------------------------------------------------- errors
def make_errors(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 12
        L, amt = funded(rng)
        n = len(L.entries())
        if variant == 0:  # bad transfer amounts
            with self.assertRaises(ValueError):
                L.transfer("alice", "bob", rng.choice(BAD_AMOUNTS), "k")
        elif variant == 1:  # bad fund / hold / fx amounts
            bad = rng.choice(BAD_AMOUNTS)
            with self.assertRaises(ValueError):
                L.fund("alice", bad, "k")
            with self.assertRaises(ValueError):
                L.hold("alice", bad, "h")
        elif variant == 2:  # self transfer / bad idempotency keys
            with self.assertRaises(ValueError):
                L.transfer("alice", "alice", 1, "k")
            with self.assertRaises(ValueError):
                L.transfer("alice", "bob", 1, rng.choice(["", None, 123, b"k", True]))
        elif variant == 3:  # unknown accounts on transfer
            with self.assertRaises(UnknownAccount):
                L.transfer("alice", "zed", 1, "k")
            with self.assertRaises(UnknownAccount):
                L.transfer("zed", "bob", 1, "k2")
        elif variant == 4:  # unknown account: fund / hold / balance / available
            with self.assertRaises(UnknownAccount):
                L.fund("zed", 100, "k")
            with self.assertRaises(UnknownAccount):
                L.hold("zed", 100, "h")
            with self.assertRaises(UnknownAccount):
                L.balance("zed")
            with self.assertRaises(UnknownAccount):
                L.available("zed")
        elif variant == 5:  # unknown account: fx either side
            L.open_account("usd", "USD")
            with self.assertRaises(UnknownAccount):
                L.fx_transfer("zed", "usd", 100, 10, "k")
            with self.assertRaises(UnknownAccount):
                L.fx_transfer("alice", "zed", 100, 10, "k2")
        elif variant == 6:  # currency mismatch: cross-currency transfer / wrong param
            L.open_account("usd", "USD")
            with self.assertRaises(LedgerError):
                L.transfer("alice", "usd", 1, "k")
            with self.assertRaises(LedgerError):
                L.transfer("alice", "bob", 1, "k2", currency=rng.choice(["USD", "EUR", "IN"]))
        elif variant == 7:  # wrong region debit rejected, home region ok
            L2 = Ledger(region="in-west")
            L2.open_account("a", home_region="eu"); L2.open_account("b")
            L2.fund("a", amt, "f")
            with self.assertRaises(WrongRegion):
                L2.transfer("a", "b", 1, "k", via_region=rng.choice(["in-west", "us-east"]))
            with self.assertRaises(WrongRegion):  # default via = ledger region
                L2.transfer("a", "b", 1, "k2")
            L2.transfer("a", "b", 1, "k3", via_region="eu")
            self.assertEqual(L2.balance("b"), 1)
            L = L2
        elif variant == 8:  # open_account validation + duplicate
            with self.assertRaises(ValueError):
                L.open_account(rng.choice(["", None, 123, b"a"]))
            with self.assertRaises(ValueError):
                L.open_account("new", rng.choice(["", "IN", "INRR", "I1R", "12A", None, 123]))
            with self.assertRaises(LedgerError):
                L.open_account("alice")
            self.assertNotIn("new", L.reconcile()[1])
        elif variant == 9:  # hold/release errors
            with self.assertRaises(LedgerError):
                L.release_hold("nope")
            L.hold("alice", 10, "h1")
            with self.assertRaises(LedgerError):
                L.hold("alice", 10, "h1")
            L.release_hold("h1")
            with self.assertRaises(LedgerError):
                L.release_hold("h1")
            with self.assertRaises(LedgerError):  # released hold id not reusable
                L.hold("alice", 10, "h1")
        elif variant == 10:  # fx same-currency + bad fx amounts
            with self.assertRaises(LedgerError):
                L.fx_transfer("alice", "bob", 100, 100, "k")
            L.open_account("usd", "USD")
            with self.assertRaises(ValueError):
                L.fx_transfer("alice", "usd", rng.choice(BAD_AMOUNTS), 10, "k2")
            with self.assertRaises(ValueError):
                L.fx_transfer("alice", "usd", 100, rng.choice(BAD_AMOUNTS), "k3")
        else:  # insufficient variants are LedgerError subclass, atomic
            self.assertTrue(issubclass(InsufficientFunds, LedgerError))
            with self.assertRaises(InsufficientFunds):
                L.transfer("bob", "alice", rng.randint(1, 10_000), "k")  # bob empty
        if variant not in (7, 9):
            self.assertEqual(len(L.entries()), n)
            self.assertEqual(L.balance("alice"), amt)
        assert_reconciled(self, L)
    return test


def make_insufficient(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 6
        L, amt = funded(rng)
        n = len(L.entries())
        if variant == 0:  # over by random margin, atomic, key reusable
            with self.assertRaises(InsufficientFunds):
                L.transfer("alice", "bob", amt + rng.randint(1, 10**6), "k")
            self.assertEqual((len(L.entries()), L.balance("alice")), (n, amt))
            x = rng.randint(1, amt)
            L.transfer("alice", "bob", x, "k")
            self.assertEqual(L.balance("bob"), x)
        elif variant == 1:  # spend, then overdraw the remainder
            x = rng.randint(1, amt - 1) if amt > 1 else 1
            L.transfer("alice", "bob", x, "t1")
            with self.assertRaises(InsufficientFunds):
                L.transfer("alice", "bob", amt - x + 1, "t2")
            self.assertEqual(L.balance("alice"), amt - x)
        elif variant == 2:  # empty account cannot send 1
            with self.assertRaises(InsufficientFunds):
                L.transfer(rng.choice(["bob", "carol", "dave"]), "alice", 1, "k")
            self.assertEqual(len(L.entries()), n)
        elif variant == 3:  # hold makes otherwise-affordable transfer fail
            hold = rng.randint(1, amt)
            L.hold("alice", hold, "h")
            with self.assertRaises(InsufficientFunds):
                L.transfer("alice", "bob", amt - hold + 1, "k")
            if amt - hold:
                L.transfer("alice", "bob", amt - hold, "k")  # exact available ok
                self.assertEqual(L.available("alice"), 0)
        elif variant == 4:  # fx insufficient is atomic + key reusable
            L.open_account("usd", "USD")
            with self.assertRaises(InsufficientFunds):
                L.fx_transfer("alice", "usd", amt + 1, 10, "fxk")
            self.assertEqual(len(L.entries()), n)
            L.fx_transfer("alice", "usd", amt, 10, "fxk")
            self.assertEqual(L.balance("usd"), 10)
        else:  # hold larger than balance / available
            with self.assertRaises(InsufficientFunds):
                L.hold("alice", amt + rng.randint(1, 9999), "h")
            self.assertEqual(L.available("alice"), amt)
            self.assertEqual(len(L.entries()), n)
        assert_reconciled(self, L)
    return test


# ---------------------------------------------------------------- hold/release
def make_hold_release(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 8
        L, amt = funded(rng, amount=rng.randint(1_000, 100_000))
        if variant == 0:  # hold reduces available, not balance, no entries
            h = rng.randint(1, amt)
            n = len(L.entries())
            L.hold("alice", h, "h1")
            self.assertEqual(L.balance("alice"), amt)
            self.assertEqual(L.available("alice"), amt - h)
            self.assertEqual(len(L.entries()), n)
        elif variant == 1:  # release frees exactly; spend then works
            h = rng.randint(1, amt)
            L.hold("alice", h, "h1"); L.release_hold("h1")
            self.assertEqual(L.available("alice"), amt)
            L.transfer("alice", "bob", amt, "t")
            self.assertEqual(L.balance("bob"), amt)
        elif variant == 2:  # multiple holds sum; releasing one frees only it
            a = rng.randint(1, amt // 3); b = rng.randint(1, amt // 3)
            L.hold("alice", a, "ha"); L.hold("alice", b, "hb")
            self.assertEqual(L.available("alice"), amt - a - b)
            L.release_hold("ha")
            self.assertEqual(L.available("alice"), amt - b)
            L.release_hold("hb")
            self.assertEqual(L.available("alice"), amt)
        elif variant == 3:  # hold the whole balance: nothing spendable
            L.hold("alice", amt, "h1")
            self.assertEqual(L.available("alice"), 0)
            with self.assertRaises(InsufficientFunds):
                L.transfer("alice", "bob", 1, "t")
            L.release_hold("h1")
            L.transfer("alice", "bob", 1, "t")
            self.assertEqual(L.balance("bob"), 1)
        elif variant == 4:  # holds are per-account
            L.fund("bob", amt, "f2")
            h = rng.randint(1, amt)
            L.hold("alice", h, "h1")
            self.assertEqual(L.available("bob"), amt)
            L.transfer("bob", "carol", amt, "t")
            self.assertEqual(L.balance("carol"), amt)
        elif variant == 5:  # receiving money raises available under an active hold
            L.hold("alice", amt, "h1")
            x = rng.randint(1, 10_000)
            L.fund("alice", x, "f2")
            self.assertEqual(L.available("alice"), x)
            L.transfer("alice", "bob", x, "t")
            self.assertEqual(L.available("alice"), 0)
        elif variant == 6:  # failed spend under hold does not consume key
            h = rng.randint(amt // 2, amt)
            L.hold("alice", h, "h1")
            with self.assertRaises(InsufficientFunds):
                L.transfer("alice", "bob", amt, "t")
            L.release_hold("h1")
            L.transfer("alice", "bob", amt, "t")
            self.assertEqual(L.balance("bob"), amt)
        else:  # hold exactly available after a spend
            x = rng.randint(1, amt - 1)
            L.transfer("alice", "bob", x, "t")
            L.hold("alice", amt - x, "h1")
            self.assertEqual(L.available("alice"), 0)
            with self.assertRaises(InsufficientFunds):
                L.hold("alice", 1, "h2")
        assert_reconciled(self, L)
    return test


# ------------------------------------------------------------------ reverse
def make_reverse(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 8
        L, amt = funded(rng, amount=rng.randint(1_000, 100_000))
        x = rng.randint(1, amt)
        if variant == 0:  # reversal restores, original entries untouched prefix
            r = L.transfer("alice", "bob", x, "t")
            before = L.entries()
            rev = L.reverse(r, "rev")
            self.assertEqual(L.entries()[:len(before)], before)
            self.assertEqual((L.balance("alice"), L.balance("bob")), (amt, 0))
            self.assertEqual(rev.tx_id, f"rev-{r.tx_id}")
            self.assertTrue(all(e.kind == "reversal" for e in rev.entries))
            self.assertEqual([(e.account_id, e.amount) for e in rev.entries],
                             [("alice", x), ("bob", -x)])
        elif variant == 1:  # same-key reversal retry is duplicate, applied once
            r = L.transfer("alice", "bob", x, "t")
            rev1 = L.reverse(r, "rev")
            n = len(L.entries())
            rev2 = L.reverse(r, "rev")
            self.assertTrue(rev2.duplicate)
            self.assertEqual(rev2.tx_id, rev1.tx_id)
            self.assertEqual(len(L.entries()), n)
            self.assertEqual(L.balance("alice"), amt)
        elif variant == 2:  # second reversal under a NEW key must not re-apply
            r = L.transfer("alice", "bob", x, "t")
            L.reverse(r, "rev1")
            n = len(L.entries())
            with self.assertRaises(LedgerError):
                L.reverse(r, "rev2")
            self.assertEqual(len(L.entries()), n)
            self.assertEqual((L.balance("alice"), L.balance("bob")), (amt, 0))
        elif variant == 3:  # reverse a funding receipt: clearing back to zero
            L2 = Ledger(); L2.open_account("a")
            r = L2.fund("a", x, "f")
            L2.reverse(r, "rev")
            self.assertEqual((L2.balance("a"), L2.balance("__clearing_INR__")), (0, 0))
            L = L2
        elif variant == 4:  # reverse an FX receipt: both currencies restored
            L.open_account("usd", "USD")
            y = rng.randint(1, 10_000)
            r = L.fx_transfer("alice", "usd", x, y, "fx", rate_note="r")
            L.reverse(r, "rev")
            self.assertEqual(L.balance("alice"), amt)
            self.assertEqual(L.balance("usd"), 0)
            self.assertEqual(L.balance("__fx_clearing_INR__"), 0)
            self.assertEqual(L.balance("__fx_clearing_USD__"), 0)
        elif variant == 5:  # reverse after later activity (funds still present)
            r = L.transfer("alice", "bob", x, "t")
            L.fund("bob", x, "f2")
            L.transfer("bob", "carol", x, "t2")
            L.reverse(r, "rev")
            self.assertEqual(L.balance("alice"), amt)
            self.assertEqual(L.balance("bob"), 0)
            self.assertEqual(L.balance("carol"), x)
        elif variant == 6:  # reversing the reversal re-applies the transfer
            r = L.transfer("alice", "bob", x, "t")
            rev = L.reverse(r, "rev")
            L.reverse(rev, "rev-rev")
            self.assertEqual((L.balance("alice"), L.balance("bob")), (amt - x, x))
        else:  # same reversal key, different original -> conflict
            r1 = L.transfer("alice", "bob", x, "t1")
            r2 = L.transfer("alice", "carol", 1, "t2") if amt > x else \
                L.fund("carol", 1, "t2")
            L.reverse(r1, "rev")
            with self.assertRaises(IdempotencyConflict):
                L.reverse(r2, "rev")
        assert_reconciled(self, L)
    return test


# ----------------------------------------------------------------------- fx
def make_fx(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 8
        src_cur, dst_cur = rng.sample(CURRENCIES, 2)
        L = Ledger(); L.open_account("src", src_cur); L.open_account("dst", dst_cur)
        amt = rng.randint(1_000, 1_000_000)
        L.fund("src", amt, "f", clearing="__clr_src__")
        x = rng.randint(1, amt); y = rng.randint(1, 100_000)
        if variant == 0:  # four balanced legs via per-currency clearings
            r = L.fx_transfer("src", "dst", x, y, "fx", rate_note="83INR=1USD")
            self.assertEqual(len(r.entries), 4)
            self.assertTrue(all(e.kind == "fx:83INR=1USD" for e in r.entries))
            self.assertEqual((L.balance("src"), L.balance("dst")), (amt - x, y))
            self.assertEqual(L.balance(f"__fx_clearing_{src_cur}__"), x)
            self.assertEqual(L.balance(f"__fx_clearing_{dst_cur}__"), -y)
        elif variant == 1:  # duplicate retry applied once
            r1 = L.fx_transfer("src", "dst", x, y, "fx", rate_note="r")
            r2 = L.fx_transfer("src", "dst", x, y, "fx", rate_note="r")
            self.assertTrue(r2.duplicate); self.assertEqual(r2.tx_id, r1.tx_id)
            self.assertEqual(L.balance("dst"), y)
        elif variant == 2:  # conflict: amount or rate note differs under same key
            L.fx_transfer("src", "dst", x, y, "fx", rate_note="r")
            with self.assertRaises(IdempotencyConflict):
                if rng.random() < 0.5:
                    L.fx_transfer("src", "dst", x, y + 1, "fx", rate_note="r")
                else:
                    L.fx_transfer("src", "dst", x, y, "fx", rate_note="other")
            self.assertEqual(L.balance("dst"), y)
        elif variant == 3:  # held funds cannot be spent via FX either
            L.hold("src", amt, "h")
            with self.assertRaises(InsufficientFunds):
                L.fx_transfer("src", "dst", 1, 1, "fx")
            L.release_hold("h")
            L.fx_transfer("src", "dst", x, y, "fx")
            self.assertEqual(L.balance("dst"), y)
        elif variant == 4:  # exact-balance FX drains src
            L.fx_transfer("src", "dst", amt, y, "fx")
            self.assertEqual(L.balance("src"), 0)
            with self.assertRaises(InsufficientFunds):
                L.fx_transfer("src", "dst", 1, 1, "fx2")
        elif variant == 5:  # 1 -> 1 tiny FX, and reverse-direction pair
            L.open_account("dst2", src_cur)
            L.fx_transfer("src", "dst", 1, 1, "fx1")
            L.fund("dst", y, "f2", clearing="__clr_dst__")
            L.fx_transfer("dst", "dst2", y, x, "fx2")
            self.assertEqual(L.balance("dst2"), x)
        elif variant == 6:  # allow_negative src may FX beyond balance
            L.open_account("credit", src_cur, allow_negative=True)
            L.fx_transfer("credit", "dst", x, y, "fx")
            self.assertEqual(L.balance("credit"), -x)
            self.assertEqual(L.balance("dst"), y)
        else:  # repeated FX accumulates clearings exactly
            total_x = total_y = 0
            for i in range(rng.randint(2, 6)):
                xi = rng.randint(1, amt // 10); yi = rng.randint(1, 1000)
                L.fx_transfer("src", "dst", xi, yi, f"fx{i}")
                total_x += xi; total_y += yi
            self.assertEqual(L.balance("dst"), total_y)
            self.assertEqual(L.balance(f"__fx_clearing_{src_cur}__"), total_x)
            self.assertEqual(L.balance(f"__fx_clearing_{dst_cur}__"), -total_y)
        assert_reconciled(self, L)
    return test


# ------------------------------------------------------- reconcile / chain
def make_reconcile_chain(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 6
        if variant == 0:  # empty ledger
            L = Ledger()
            self.assertTrue(L.verify_chain())
            self.assertEqual(L.reconcile(), (True, {}))
            L.open_account("a")
            self.assertEqual(L.reconcile(), (True, {"a": 0}))
        elif variant == 1:  # mixed activity rebuilds exactly
            L, amt = funded(rng)
            L.open_account("usd", "USD")
            for i in range(rng.randint(3, 15)):
                L.transfer("alice", rng.choice(["bob", "carol", "dave"]),
                           rng.randint(1, 100), f"t{i}")
            L.fx_transfer("alice", "usd", 500, 6, "fx")
            r = L.transfer("alice", "bob", 10, "tr")
            L.reverse(r, "rev")
            L.hold("alice", 10, "h")
            ok, rebuilt = L.reconcile()
            self.assertTrue(ok)
            self.assertEqual(rebuilt["usd"], 6)
        elif variant == 2:  # entries() is an immutable snapshot tuple
            L, amt = funded(rng)
            snap = L.entries()
            self.assertIsInstance(snap, tuple)
            L.transfer("alice", "bob", 1, "t")
            self.assertEqual(len(snap), 2)
            self.assertEqual(len(L.entries()), 4)
        elif variant == 3:  # seq strictly increasing, genesis prev_hash
            L, amt = funded(rng)
            for i in range(rng.randint(1, 20)):
                L.transfer("alice", "bob", 1, f"t{i}")
            entries = L.entries()
            self.assertEqual(entries[0].prev_hash, "GENESIS")
            self.assertEqual([e.seq for e in entries],
                             list(range(1, len(entries) + 1)))
        elif variant == 4:  # per-currency zero-sum incl. clearings, manual sum
            L, amt = funded(rng)
            L.open_account("eur", "EUR"); L.open_account("usd", "USD")
            L.fx_transfer("alice", "eur", 1000, 11, "fx1")
            L.fund("usd", 500, "f2", clearing="__clr_usd__")
            per_cur = {}
            for e in L.entries():
                per_cur[e.currency] = per_cur.get(e.currency, 0) + e.amount
            self.assertEqual(per_cur, {"INR": 0, "EUR": 0, "USD": 0})
        else:  # balance cache equals rebuilt after random small transfers
            L, amt = funded(rng, amount=100_000)
            model = {"alice": 100_000, "bob": 0, "carol": 0, "dave": 0}
            for i in range(rng.randint(5, 30)):
                src = rng.choice([a for a, b in model.items() if b > 0])
                dst = rng.choice([a for a in model if a != src])
                x = rng.randint(1, min(model[src], 1000))
                L.transfer(src, dst, x, f"t{i}")
                model[src] -= x; model[dst] += x
            ok, rebuilt = L.reconcile()
            self.assertTrue(ok)
            for a, b in model.items():
                self.assertEqual(rebuilt[a], b)
        assert_reconciled(self, L)
    return test


def make_tamper(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 10
        L, amt = funded(rng)
        for i in range(rng.randint(1, 8)):
            L.transfer("alice", "bob", rng.randint(1, 100), f"t{i}")
        self.assertTrue(L.verify_chain())
        e = rng.choice(L.entries())
        if variant == 0:
            object.__setattr__(e, "amount", e.amount + rng.randint(1, 9999))
        elif variant == 1:
            object.__setattr__(e, "prev_hash", "0" * 64)
        elif variant == 2:
            object.__setattr__(e, "entry_hash", "f" * 64)
        elif variant == 3:
            object.__setattr__(e, "tx_id", "tx-forged")
        elif variant == 4:
            object.__setattr__(e, "kind", e.kind + "-forged")
        elif variant == 5:
            object.__setattr__(e, "seq", e.seq + 1000)
        elif variant == 6:
            object.__setattr__(e, "currency", "USD" if e.currency != "USD" else "EUR")
        elif variant == 7:  # drop / reorder / duplicate an entry
            mode = rng.randint(0, 2)
            if mode == 0:
                L._entries.pop(rng.randrange(len(L._entries)))
            elif mode == 1 and len(L._entries) > 2:
                L._entries[0], L._entries[1] = L._entries[1], L._entries[0]
            else:
                L._entries.append(L._entries[-1])
        elif variant == 8:  # forge the chain head
            L._last_hash = "a" * 64
        else:  # balance-cache tamper: chain ok, reconcile must fail
            L._balances["bob"] += rng.randint(1, 9999)
            self.assertTrue(L.verify_chain())
            self.assertFalse(L.reconcile()[0])
            return
        self.assertFalse(L.verify_chain())
        self.assertFalse(L.reconcile()[0])
    return test


# ------------------------------------------------------------ random walk
def make_random_walk(seed, j):
    def test(self):
        rng = random.Random(seed)
        names = [f"acct{i}" for i in range(rng.randint(3, 6))]
        L = Ledger()
        for n in names:
            L.open_account(n)
        model = {n: 0 for n in names}
        total_funded = 0
        for step in range(rng.randint(10, 30)):
            action = rng.random()
            if action < 0.25 or not any(model.values()):
                dst = rng.choice(names); x = rng.randint(1, 5000)
                L.fund(dst, x, f"s{step}")
                model[dst] += x; total_funded += x
            elif action < 0.85:
                src = rng.choice([a for a, b in model.items() if b > 0])
                dst = rng.choice([a for a in names if a != src])
                x = rng.randint(1, model[src])
                r = L.transfer(src, dst, x, f"s{step}")
                model[src] -= x; model[dst] += x
                if rng.random() < 0.2:  # occasional immediate reversal
                    L.reverse(r, f"s{step}-rev")
                    model[src] += x; model[dst] -= x
            else:  # hold + release round-trip, balances unchanged
                src = rng.choice([a for a, b in model.items() if b > 0])
                h = rng.randint(1, model[src])
                L.hold(src, h, f"h{step}")
                self.assertEqual(L.available(src), model[src] - h)
                L.release_hold(f"h{step}")
                self.assertEqual(L.available(src), model[src])
        for n in names:
            self.assertEqual(L.balance(n), model[n])
            self.assertGreaterEqual(model[n], 0)
        self.assertEqual(sum(model.values()), total_funded)
        self.assertEqual(L.balance("__clearing_INR__"), -total_funded)
        assert_reconciled(self, L)
    return test


# -------------------------------------------------------------- concurrency
def _run_threads(tc, workers):
    barrier = threading.Barrier(len(workers))
    errors = []

    def wrap(fn):
        def go():
            try:
                barrier.wait(timeout=10)
                fn()
            except Exception as exc:  # collected, asserted by caller
                errors.append(exc)
        return go

    threads = [threading.Thread(target=wrap(w)) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    tc.assertFalse(any(t.is_alive() for t in threads), "deadlock / stuck thread")
    return errors


def make_concurrency(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 8
        if variant == 0:  # concurrent debits: exactly the affordable subset wins
            L, amt = funded(rng, amount=1000)
            ok = []
            def make(i):
                def go():
                    try:
                        L.transfer("alice", "bob", 200, f"c{i}"); ok.append(i)
                    except InsufficientFunds:
                        pass
                return go
            errors = _run_threads(self, [make(i) for i in range(12)])
            self.assertEqual(errors, [])
            self.assertEqual(len(ok), 5)
            self.assertEqual((L.balance("alice"), L.balance("bob")), (0, 1000))
        elif variant == 1:  # same idempotency key raced: applied exactly once
            L, amt = funded(rng, amount=10_000)
            x = rng.randint(1, 1000)
            errors = _run_threads(self, [
                (lambda: L.transfer("alice", "bob", x, "same")) for _ in range(12)])
            self.assertEqual(errors, [])
            self.assertEqual(L.balance("bob"), x)
        elif variant == 2:  # opposite directions: sorted locks, no deadlock
            L, amt = funded(rng, amount=10_000)
            L.fund("bob", 10_000, "f2")
            def loop(a, b, p):
                def go():
                    for i in range(25):
                        L.transfer(a, b, 1, f"{p}{i}")
                return go
            errors = _run_threads(self, [loop("alice", "bob", "ab"),
                                         loop("bob", "alice", "ba")])
            self.assertEqual(errors, [])
            self.assertEqual(L.balance("alice") + L.balance("bob"), 20_000)
        elif variant == 3:  # disjoint pairs raced: hash chain must stay valid
            L = Ledger()
            pairs = [(f"s{i}", f"d{i}") for i in range(8)]
            for s, d in pairs:
                L.open_account(s); L.open_account(d); L.fund(s, 1000, f"f-{s}")
            def make(s, d):
                def go():
                    for i in range(25):
                        L.transfer(s, d, 28, f"t-{s}-{i}")
                return go
            errors = _run_threads(self, [make(s, d) for s, d in pairs])
            self.assertEqual(errors, [])
            for s, d in pairs:
                self.assertEqual((L.balance(s), L.balance(d)), (300, 700))
        elif variant == 4:  # same key, disjoint pairs: one wins, other conflicts
            L = Ledger()
            for n in ("a", "b", "c", "d"):
                L.open_account(n)
            L.fund("a", 1000, "fa"); L.fund("c", 1000, "fc")
            errors = _run_threads(self, [
                lambda: L.transfer("a", "b", 500, "same-key"),
                lambda: L.transfer("c", "d", 500, "same-key"),
            ])
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], IdempotencyConflict)
            self.assertEqual(L.balance("b") + L.balance("d"), 500)
        elif variant == 5:  # concurrent holds: exactly affordable subset reserves
            L, amt = funded(rng, amount=1000)
            ok = []
            def make(i):
                def go():
                    try:
                        L.hold("alice", 200, f"h{i}"); ok.append(i)
                    except InsufficientFunds:
                        pass
                return go
            errors = _run_threads(self, [make(i) for i in range(12)])
            self.assertEqual(errors, [])
            self.assertEqual(len(ok), 5)
            self.assertEqual(L.available("alice"), 0)
            self.assertEqual(L.balance("alice"), 1000)
        elif variant == 6:  # concurrent first funds share one clearing account
            L = Ledger()
            names = [f"u{i}" for i in range(8)]
            for n in names:
                L.open_account(n)
            errors = _run_threads(self, [
                (lambda n=n: L.fund(n, 100, f"f-{n}")) for n in names])
            self.assertEqual(errors, [])
            self.assertEqual(L.balance("__clearing_INR__"), -800)
            for n in names:
                self.assertEqual(L.balance(n), 100)
        else:  # concurrent reversal, same key: restored exactly once
            L, amt = funded(rng, amount=10_000)
            r = L.transfer("alice", "bob", 4000, "t")
            errors = _run_threads(self, [
                (lambda: L.reverse(r, "rev")) for _ in range(10)])
            self.assertEqual(errors, [])
            self.assertEqual((L.balance("alice"), L.balance("bob")), (10_000, 0))
        assert_reconciled(self, L)
    return test


# --------------------------------------------------------------------- misc
def make_misc(seed, j):
    def test(self):
        rng = random.Random(seed)
        variant = j % 7
        if variant == 0:  # defaults: INR, ledger home region, zero balance
            region = rng.choice(REGIONS)
            L = Ledger(region=region); L.open_account("a"); L.open_account("b")
            self.assertEqual((L.balance("a"), L.available("a")), (0, 0))
            L.fund("a", 100, "f")
            r = L.transfer("a", "b", 40, "t")  # default via = home region
            self.assertTrue(all(e.currency == "INR" for e in r.entries))
        elif variant == 1:  # lowercase currency stored normalised
            cur = rng.choice(CURRENCIES)
            L = Ledger(); L.open_account("a", cur.lower()); L.open_account("b", cur.lower())
            L.fund("a", 100, "f", clearing="__clr__")
            r = L.transfer("a", "b", 1, "t")
            self.assertTrue(all(e.currency == cur for e in r.entries))
        elif variant == 2:  # exotic account ids are fine
            a, b = rng.choice([("user:42", "user:43"), ("खाता-१", "खाता-२"),
                               ("a b", "c d"), ("x" * 200, "y" * 200)])
            L = Ledger(); L.open_account(a); L.open_account(b)
            L.fund(a, 100, "f"); L.transfer(a, b, 100, "t")
            self.assertEqual(L.balance(b), 100)
        elif variant == 3:  # receipt fields
            L, amt = funded(rng)
            r = L.transfer("alice", "bob", 5, "my-key")
            self.assertEqual(r.idempotency_key, "my-key")
            self.assertTrue(r.tx_id)
            self.assertIsInstance(r.entries, tuple)
            self.assertFalse(r.duplicate)
        elif variant == 4:  # available == balance when no holds, after activity
            L, amt = funded(rng)
            x = rng.randint(1, amt)
            L.transfer("alice", "bob", x, "t")
            self.assertEqual(L.available("alice"), L.balance("alice"))
            self.assertEqual(L.available("bob"), x)
        elif variant == 5:  # two ledgers fully independent
            L1, amt = funded(rng)
            L2, _ = funded(rng, amount=amt)
            L1.transfer("alice", "bob", amt, "t")
            self.assertEqual(L2.balance("alice"), amt)
            self.assertEqual(L2.balance("bob"), 0)
            L = L1
            assert_reconciled(self, L2)
        else:  # 1-unit minimum everywhere
            L = Ledger(); L.open_account("a"); L.open_account("b")
            L.fund("a", 1, "f")
            L.hold("a", 1, "h"); L.release_hold("h")
            r = L.transfer("a", "b", 1, "t")
            L.reverse(r, "rev")
            self.assertEqual((L.balance("a"), L.balance("b")), (1, 0))
        assert_reconciled(self, L)
    return test


# ------------------------------------------------------------- registration
COUNTS = [
    ("transfer", 1400, make_transfer),
    ("fund", 800, make_fund),
    ("idempotency", 900, make_idempotency),
    ("idempotency_conflict", 600, make_idempotency_conflict),
    ("errors", 1100, make_errors),
    ("insufficient", 700, make_insufficient),
    ("hold_release", 900, make_hold_release),
    ("reverse", 900, make_reverse),
    ("fx", 900, make_fx),
    ("reconcile_chain", 800, make_reconcile_chain),
    ("tamper", 400, make_tamper),
    ("random_walk", 700, make_random_walk),
    ("concurrency", 152, make_concurrency),
    ("misc", 348, make_misc),
]
GENERATED_TEST_COUNT = sum(c for _, c, _ in COUNTS)
assert GENERATED_TEST_COUNT > 10_000, GENERATED_TEST_COUNT


class TestOption4Fuzz10k(unittest.TestCase):
    """Generated methods are attached below; each is a separate test."""


_counter = itertools.count()
for _category, _count, _factory in COUNTS:
    for _j in range(_count):
        _idx = next(_counter)
        _name = f"test_{_idx:05d}_{_category}_{_j:04d}"
        _fn = _factory(BASE_SEED + _idx, _j)
        _fn.__name__ = _name
        setattr(TestOption4Fuzz10k, _name, _fn)

if __name__ == "__main__":
    unittest.main()

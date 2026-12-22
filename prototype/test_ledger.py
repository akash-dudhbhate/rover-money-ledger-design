import threading, unittest
from ledger import Ledger, InsufficientFunds, IdempotencyConflict, WrongRegion, UnknownAccount

def make():
    L=Ledger(); L.open_account("alice"); L.open_account("bob"); L.open_account("carol")
    L.fund("alice",10000,"fund-1"); return L

class TestLedger(unittest.TestCase):
    def test_transfer_balances_and_zero_sum(self):
        L=make(); L.transfer("alice","bob",2500,"t1")
        self.assertEqual((L.balance("alice"),L.balance("bob")),(7500,2500))
        self.assertTrue(L.reconcile()[0])
    def test_idempotent_retry_no_double(self):
        L=make(); r1=L.transfer("alice","bob",1000,"k"); r2=L.transfer("alice","bob",1000,"k")
        self.assertTrue(r2.duplicate); self.assertEqual(r1.tx_id,r2.tx_id); self.assertEqual(L.balance("bob"),1000)
    def test_idempotency_conflict(self):
        L=make(); L.transfer("alice","bob",1000,"k")
        with self.assertRaises(IdempotencyConflict): L.transfer("alice","bob",999,"k")
    def test_insufficient_no_partial(self):
        L=make(); n=len(L.entries())
        with self.assertRaises(InsufficientFunds): L.transfer("alice","bob",10001,"k")
        self.assertEqual(len(L.entries()),n); self.assertEqual(L.balance("alice"),10000)
    def test_validation(self):
        L=make()
        for amt in (0,-5,10.5,True,"100",None):
            with self.assertRaises(ValueError): L.transfer("alice","bob",amt,"k"+str(amt))
        with self.assertRaises(ValueError): L.transfer("alice","alice",1,"self")
        with self.assertRaises(UnknownAccount): L.transfer("alice","zed",1,"u")
    def test_concurrent_no_overdraft(self):
        L=make(); ok=[]
        def go(i):
            try: L.transfer("alice","bob",1000,f"c{i}"); ok.append(i)
            except InsufficientFunds: pass
        ts=[threading.Thread(target=go,args=(i,)) for i in range(50)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(len(ok),10); self.assertEqual(L.balance("alice"),0); self.assertTrue(L.reconcile()[0])
    def test_opposite_direction_no_deadlock(self):
        L=make(); L.fund("bob",10000,"fund-2")
        def loop(a,b,p):
            for i in range(200): L.transfer(a,b,1,f"{p}{i}")
        ts=[threading.Thread(target=loop,args=("alice","bob","ab")),threading.Thread(target=loop,args=("bob","alice","ba"))]
        [t.start() for t in ts]; [t.join(timeout=10) for t in ts]
        self.assertFalse(any(t.is_alive() for t in ts)); self.assertTrue(L.reconcile()[0])
    def test_concurrent_same_idempotency_key_once(self):
        L=make()
        ts=[threading.Thread(target=lambda: L.transfer("alice","bob",500,"same")) for _ in range(20)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(L.balance("bob"),500)
    def test_wrong_region_rejected_home_ok(self):
        L=Ledger(region="eu"); L.open_account("a",home_region="in-west"); L.open_account("b")
        L2ok=False
        # fund via clearing home eu would debit clearing; instead fund then transfer via wrong region
        L.fund("a",1000,"f")  # clearing debit, a credited
        with self.assertRaises(WrongRegion): L.transfer("a","b",100,"t",via_region="eu")
        L.transfer("a","b",100,"t2",via_region="in-west"); self.assertEqual(L.balance("b"),100)
    def test_reversal_compensating(self):
        L=make(); r=L.transfer("alice","bob",3000,"t"); L.reverse(r,"rev1")
        self.assertEqual((L.balance("alice"),L.balance("bob")),(10000,0)); self.assertTrue(L.reconcile()[0])
        self.assertTrue(L.reverse(r,"rev1").duplicate)
    def test_hold_blocks_spend_release_frees(self):
        L=make(); L.hold("alice",8000,"h1"); self.assertEqual(L.available("alice"),2000)
        with self.assertRaises(InsufficientFunds): L.transfer("alice","bob",3000,"t")
        L.release_hold("h1"); L.transfer("alice","bob",3000,"t2"); self.assertEqual(L.balance("bob"),3000)
    def test_hash_chain_tamper_detected(self):
        L=make(); L.transfer("alice","bob",100,"t"); self.assertTrue(L.verify_chain())
        e=L._entries[-1]; object.__setattr__(e,"amount",999999)
        self.assertFalse(L.verify_chain()); self.assertFalse(L.reconcile()[0])
    def test_fx_balanced_per_currency(self):
        L=Ledger(); L.open_account("inr_acct","INR"); L.open_account("usd_acct","USD")
        L.fund("inr_acct",830000,"f")  # ₹8300.00 in paise
        L.fx_transfer("inr_acct","usd_acct",830000,10000,"fx1",rate_note="83INR=1USD")
        self.assertEqual(L.balance("usd_acct"),10000); self.assertTrue(L.reconcile()[0])
    def test_currency_mismatch_rejected(self):
        L=Ledger(); L.open_account("a","INR"); L.open_account("b","USD"); L.fund("a",1000,"f")
        with self.assertRaises(Exception): L.transfer("a","b",100,"t")
    def test_rebuild_equals_cache(self):
        L=make()
        for i in range(100): L.transfer("alice","bob",10,f"t{i}")
        ok,rebuilt=L.reconcile(); self.assertTrue(ok); self.assertEqual(rebuilt["bob"],1000)

if __name__=="__main__": unittest.main()

"""Benchmark Option 4 ledger: throughput + invariant check (stdlib only)."""
import threading, time
from ledger import Ledger

def main():
    L=Ledger(); N_ACCT=100
    for i in range(N_ACCT): L.open_account(f"a{i}")
    for i in range(N_ACCT): L.fund(f"a{i}",10_000_000,f"fund{i}")
    N=20000; t0=time.perf_counter()
    for i in range(N):
        L.transfer(f"a{i%N_ACCT}",f"a{(i+1)%N_ACCT}",100,f"tx{i}")
    dt=time.perf_counter()-t0
    # concurrent opposite-direction stress
    def loop(a,b,p):
        for i in range(2000): L.transfer(a,b,1,f"{p}{i}")
    t1=time.perf_counter()
    ts=[threading.Thread(target=loop,args=("a0","a1","x")),threading.Thread(target=loop,args=("a1","a0","y"))]
    [t.start() for t in ts]; [t.join() for t in ts]
    dt2=time.perf_counter()-t1
    # DSA check: available() stays O(1) with many active holds
    for i in range(5000): L.hold("a0",1,f"hold{i}")
    t2=time.perf_counter()
    for _ in range(20000): L.available("a0")
    dt3=time.perf_counter()-t2
    # statement page + balance-at-seq via bisect/prefix sums
    t3=time.perf_counter()
    for _ in range(20000):
        L.entries_for_account("a0",after_seq=1000,limit=50); L.balance_at("a0",1000)
    dt4=time.perf_counter()-t3
    ok,rebuilt=L.reconcile()
    print(f"sequential: {N} transfers in {dt:.3f}s = {N/dt:,.0f} tx/s")
    print(f"concurrent opposite: 4000 transfers in {dt2:.3f}s = {4000/dt2:,.0f} tx/s, no deadlock")
    print(f"available() x20000 with 5000 active holds: {dt3:.3f}s (O(1) held total)")
    print(f"statement page+balance_at x20000: {dt4:.3f}s (bisect + prefix sums)")
    print(f"entries={len(L.entries())} reconcile_ok={ok} chain_ok={L.verify_chain()}")
    print("Honest: single-process logic cost only; production bound is consensus/DB commit + cross-region RTT.")
    assert ok
if __name__=="__main__": main()

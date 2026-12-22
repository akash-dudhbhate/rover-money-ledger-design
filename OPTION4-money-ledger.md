# Cross-Region Money Ledger

**Author:** Akash Dudhbhate
**Challenge:** Rover system-design challenge, option 4 (fourth complete design; main pick remains Option 2)
**Companion:** `prototype/ledger.py` + `prototype/test_ledger.py` (15 tests) + `prototype/benchmark_ledger.py`

## Summary

Move money between accounts across regions with **no cent created or
lost**, full audit trail, concurrent transfers. Core decision:
**double-entry, append-only, one home writer region per account.**
Balances are a rebuildable cache; the immutable balanced ledger is
truth. Eventual consistency for the debit itself is rejected —
overdraft is not a rounding error, it is someone else's money.

```mermaid
flowchart LR
    C[Client + idempotency key] --> API[API region]
    API -->|forward if not home| HOME[Home region of source account]
    HOME --> TX[Atomic tx: lock accounts sorted<br/>check balance+holds, append balanced entries]
    TX --> LED[(Append-only ledger<br/>hash-chained)]
    LED --> REP[Async replication<br/>reads / statements]
    LED --> REC[Reconciliation<br/>sum per currency = 0]
```

## 1. Requirements / invariants (the actual spec)

1. Per transaction, per currency: `sum(signed entries) = 0`.
2. No account (except explicit clearing/credit accounts) goes negative; holds reduce available, not balance.
3. Retry with same idempotency key ⇒ original receipt, never double-apply; same key + different payload ⇒ conflict error.
4. Entries immutable; corrections = compensating reversal entries.
5. Audit: any balance rebuildable from entries alone; tampering detectable.
6. Money = integer minor units (paise/cents) + explicit currency. Floats banned — `0.1+0.2` has no place near money.

## 2. Data model

```
accounts(id, currency, home_region, allow_negative, status)
entries(seq, tx_id, account_id, amount_signed, currency, kind,
        prev_hash, entry_hash, created_at)   -- append-only
transfers(idempotency_key UNIQUE, fingerprint, tx_id, state)
holds(id, account_id, amount, state, expires_at)
balances(account_id, amount, last_seq)       -- cache, rebuildable
```
`entry_hash = SHA256(seq, tx_id, account, amount, currency, kind, prev_hash)`.

## 3. Transfer flow (atomicity)

1. Validate amount (positive int), accounts, currency match.
2. Route to **source account's home region** (debit authority). Wrong region ⇒ forward/reject, never write locally (prototype: `WrongRegion`, tested).
3. In one DB transaction: lock both account rows **in sorted account_id order** (deadlock-free: A→B and B→A take locks in same order; tested 200+200 concurrent), check idempotency table, check `balance − active holds ≥ amount`, append two balanced entries, update balance cache, store receipt. Commit = the only ack point.
4. Crash before commit ⇒ nothing happened, retry safe. Crash after commit, ack lost ⇒ retry hits idempotency key, returns original receipt. This is effectively-once, same pattern as Option 2.

## 4. Cross-region: options honestly compared

| Approach | Consistency | Cost |
|---|---|---|
| **Home-region writer + async read replicas (chosen)** | Strong per account; remote write pays RTT to home | Simple, correct; home-region outage pauses its accounts' debits |
| Raft/Paxos per shard across regions | Strong, survives region loss | Every commit pays quorum RTT; operationally heavy; still partition = minority side unavailable (CAP doesn't negotiate) |
| Eventual + escrow/reservation | Available everywhere | Overdraft/double-spend window unless escrow pre-funded per region — then it's home-writer with extra steps and stranded liquidity |
| 2PC across regions per transfer | Strong | Coordinator failure blocks; latency; avoided by single-writer-per-account: cross-account tx is local to source home, credit leg replicates |

Credit to a foreign-home account: entry is committed in source-home ledger; destination balance materialises via replication — show as `pending_credit` until applied, never invent spendable money early. Within region: Raft-replicated DB (or managed multi-AZ Postgres) so home writer ≠ single machine.

## 5. FX, holds, reversals, fees

- **FX:** two balanced legs via per-currency clearing accounts, rate recorded on tx (`fx:83INR=1USD` in prototype); spread/fees = explicit entry to fee account, never silent rounding. Rounding remainder goes to a named rounding account so zero-sum holds exactly.
- **Holds** (card auth style): reserve available, capture = transfer, release/expiry frees. Tested.
- **Reversal:** compensating entries referencing original tx; original untouched. Tested + idempotent.
- **External funding:** clearing account (`allow_negative`) → user, still balanced; reconciliation vs bank statement is the real-world check.

## 6. Audit & reconciliation

Continuous jobs: per-currency zero-sum, hash-chain verify, balance-cache vs rebuilt-from-entries diff, clearing accounts vs bank/PSP statements, orphan `pending_credit` age alarm. Any mismatch pages a human; auto-"fix" by editing entries is forbidden — compensating entry with reason + approver.

## 7. Failure table

| Failure | Behaviour |
|---|---|
| Client retry / duplicate request | Idempotency key returns original receipt |
| Crash mid-tx | DB tx atomic: all or nothing |
| Home region down | Its debits pause (fail-closed); other regions unaffected; reads from replicas labelled stale |
| Network partition | Minority side cannot debit — chosen deliberately over double-spend |
| Concurrent opposite transfers | Sorted lock order, no deadlock (tested) |
| 50 concurrent debits > balance | Exactly affordable subset succeeds, rest `InsufficientFunds`, no partial (tested: 10/50) |
| Tampered entry | Hash chain breaks, reconciliation fails (tested) |
| Clock skew | Ordering by ledger `seq`, never wall clock |

## 8. Scale math (illustrative)

Entry ≈ 100 bytes; 10M transfers/day = 20M entries ≈ 2 GB/day raw, ~730 GB/yr before compression/indexes — partition by month + account shard, archive cold partitions to object storage with hash anchors retained. Hot account (merchant settlement) serialises on its row: shard sub-accounts / batch netting for that account only. Throughput bound is DB commit + replication, not ledger logic (prototype logic: ~39k tx/s single process — proves logic cheap, not production capacity).

## 9. Security

AuthN/Z per account owner, signed requests, idempotency keys scoped per client, amount/currency allowlists, velocity limits (Option 3 machinery), dual-approval for manual compensating entries, PII minimised in ledger (account IDs, not names), encryption at rest/in transit, audit log of reads too.

## 10. Trade-offs / what I'd revisit

Home-writer trades availability during home outage for correctness — right for money, wrong for likes. If regulators require in-country data residency, home region = account's country, which this design already gives. Next steps before production: real Postgres/Raft integration test, partition/chaos test, formal invariant check (TLA+ sketch), statement reconciliation against a PSP sandbox.

**Key line:** correctness comes from balanced immutable entries + atomic per-account serialisation + idempotency; distribution is contained by giving every account one home writer region.

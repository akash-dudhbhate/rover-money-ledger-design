# Cross-Region Money Ledger

**Author:** Akash Dudhbhate
**Challenge:** Rover system-design challenge, option 4 (fourth complete design; main pick remains Option 2)
**Companion:** `prototype/ledger.py` + `prototype/test_ledger.py` (15 tests) +
`prototype/test_ledger_security.py` (30 tests) +
`prototype/test_ledger_audit_regressions.py` (95 tests) +
`prototype/test_option4_fuzz_10k.py` (10,600 generated cases) +
`prototype/benchmark_ledger.py` — **10,740 tests, one command in README**
(plus 2,408 distinct attack scenarios in `prototype/attack_scenarios.py`,
counted separately; see `ATTACK-SCENARIOS.md` and `TESTING.md`)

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
3. Retry with same idempotency key (scoped per client, so one client cannot
   squat or probe another's keys) ⇒ original receipt, never double-apply;
   same key + different payload ⇒ conflict error; a failed attempt
   (insufficient funds, wrong region, frozen) never consumes the key.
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

- **FX:** two balanced legs via per-currency clearing accounts, rate recorded
  on tx. Two entry points, honestly distinguished: `fx_transfer_rate` derives
  the dst amount from an explicit rational rate (`floor(src·num/den)`, exact
  fractional remainder reported and retained by clearing as spread, dust
  that floors to 0 rejected — never vanished, never rounded up for the
  customer); plain `fx_transfer` takes a caller-supplied dst amount, which
  in production must be a signed, expiring quote from pricing — a caller who
  can invent dst_amount can invent dst-currency money, and no amount of
  double-entry fixes an authorisation hole. Fees are an explicit leg
  (`transfer_with_fee`, atomic 3 legs), never silent rounding; splits use
  largest-remainder (`split_amount`, parts sum to the total exactly) and
  percentage fees use exact integer `bps_fee` (floor/ceil/half-even).
- **Holds** (card auth style): reserve available, capture settles ≤ held
  atomically and releases the remainder, release/expiry frees (expiry via
  min-heap, lazy deletion). Held totals are maintained per account, so
  `available` is O(1), not a scan over every hold. Tested.
- **Reversal:** compensating entries referencing original tx; original
  untouched, idempotent, and **verified against the stored transaction**
  (O(1) tx index) — a fabricated or altered receipt is rejected, so
  reversal cannot mint or steal. The reversal must itself be funded: if
  the credit was already spent it raises `InsufficientFunds` (key and
  already-reversed mark unconsumed, retryable after top-up; production
  routes to suspense/collections) instead of forcing a negative balance.
- **External funding:** per-currency clearing account (`allow_negative`,
  reserved `__name__` system accounts that users cannot pre-open or name
  as a source) → user, still balanced; reconciliation vs bank statement
  is the real-world check.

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
| Tampered entry | Hash chain breaks, reconciliation fails (tested); optional HMAC-keyed chain so recomputing plain SHA-256 links does not forge a valid chain — key custody + external hash anchors still required, a hash chain alone is tamper-evidence, not tamper-proofing |
| Forged/altered reversal receipt | Verified against stored tx, rejected + audit-logged (tested) |
| Clearing/system account named as transfer/FX/hold source | Rejected + audit-logged — clearing is `allow_negative`, so without this guard the debit always succeeded and minted money (found in adversarial audit, regression-tested); only privileged internal legs (funding, FX clearing, verified reversal) may debit system accounts |
| Reversal after credit spent | `InsufficientFunds`, no negative balance, retryable (tested) |
| Frozen account (fraud) | Debits/holds/captures/reversal-debits blocked, credits still land; freezing a clearing account blocks its debits too, including the FX dst-currency clearing leg (tested) |
| Clearing name created for wrong currency | Canonical `__clearing_XXX__`/`__fx_clearing_XXX__` names rejected for a non-XXX account — otherwise the name exists with the wrong currency and that currency's funding/FX is permanently poisoned (tested) |
| Oversized amount/id/key | Capped (amount ≤ 10^18 minor units, int64 headroom) before any hashing/state change |
| Subclass type confusion (`int`/`str` subclass, lying dunders) | Exact-type validation: a negative-valued int subclass previously passed `isinstance` checks and debited the destination; a str subclass impersonated other accounts/clients/holds and spoofed the kind allowlist (found in third audit, regression-tested) |
| Derived-state tamper (idempotency/reversed/system-flag/heap/locks) | `reconcile()` checks derived state entries imply — one idempotency record per tx covering every tx, fingerprint exactly describing its tx's legs, reversal legs exactly negating the original, tx_id client/key digest, captured hold bound to its capture, prefix balances never negative for non-credit accounts, final-balance cap, held ≤ balance, reserved-name ⇔ system meta, hold/heap consistency, aux key sets, unaliased locks/audit/clock/containers — reports `False`, never raises or hangs on a tampered tx lock (tested) |
| FX destination is its own dst-currency clearing | Rejected + audit-logged: the clearing debit and destination credit would net to zero on one account, debiting src and crediting nobody (burn); FX to a different system account (clearing repayment) still works (tested) |
| Raising/broken clock | Sweep fails closed (holds stay reserved), capture of an expiring hold raises `LedgerError`, audit timestamps sanitised and clamped append-order monotonic (a backwards clock cannot backdate audit records); a clock that re-enters the ledger is blocked inside the clock call (nested public calls raise `LedgerError`, treated as a broken clock) — previously it deadlocked capture and mutated balances during a rejection (round 11, tested) |
| Failed/conflicting FX | Pre-validated before clearing creation: no fx clearing accounts created as a side effect, key not consumed (tested); freeze/hold/release/expiry are tx-serialised, so a freeze also cannot land mid-creation and fail the FX after creating clearings (tested) |
| Reconcile under concurrent holds/freeze/audit | Every state mutation (hold/release/expiry/freeze included) is tx-serialised and reconcile snapshots the audit ring under its lock — no half-applied hold/audit update can false-alarm tamper (tested, incl. deterministic pause mid-hold-insert) |
| Oversized custom clearing name | `fund(clearing=...)` length-capped at `MAX_ID_LEN` before the reserved-name regex — an unbounded name previously created a system account reconcile itself then flagged (tested) |
| Identifier impersonation (NFD/fullwidth/invisible twins) | Identifiers must be NFKC-normalised; unassigned/private-use/variation-selector/edge-space forms and content-free account ids rejected — an NFD `café` or fullwidth `＿＿clearing_INR＿＿` previously opened as a distinct account displaying as the original (sixth audit, tested). Cyrillic/Latin homoglyphs remain distinct by design (no stdlib confusable skeleton) |
| Reserved-namespace / clearing lookalikes | The whole `__` prefix is system-only for user accounts; canonical clearing names must use the exact spelling — `__CLEARING_INR__`/`__clearing_inr__` previously fragmented the clearing pool, and `fund()` could drain the FX pool via `__fx_clearing_INR__` (sixth audit, tested) |
| Long reversal chains | First reversal is `rev-<orig>`; reversing a reversal mints bounded `rev2-<digest>` — the old `rev-rev-…` growth was quadratic in stored bytes, crossed reconcile's cap so legit state flagged tamper, and made a legit tx un-reversible after ~2,043 rounds (sixth audit, tested) |
| Clock skew | Ordering by ledger `seq`, never wall clock |

## 8. Scale math (illustrative)

Entry ≈ 100 bytes; 10M transfers/day = 20M entries ≈ 2 GB/day raw, ~730 GB/yr before compression/indexes — partition by month + account shard, archive cold partitions to object storage with hash anchors retained. Hot account (merchant settlement) serialises on its row: shard sub-accounts / batch netting for that account only. Throughput bound is DB commit + replication, not ledger logic (prototype
logic measured ~18–33k tx/s across audit runs single process on the (noisy) dev VM after the hardening
pass added tx/statement indexes and audit checks — proves logic cheap,
not production capacity; the in-process tx lock is the prototype's
stand-in for per-shard serialisation and is the first thing production
replaces with row locks / shard leaders).

## 9. Security

In the prototype core (tested): client-scoped idempotency keys, reserved
system accounts, transfer-kind allowlist (funding/reversal/FX kinds cannot
be spoofed by callers, including via str-subclass equality tricks —
validation is exact-type, not `isinstance`), amount/identifier/key caps,
home-region debit
authority on transfer/FX/hold/capture, account freeze, verified reversals,
atomic validate-before-mutate append, bounded audit ring of rejected
attempts (conflicts, insufficient funds, wrong region, frozen debits,
forged receipts, double reversals), optional HMAC chain.

Prototype scope, honestly: the single-process model does **not** model
`pending_credit` (a credit to a foreign-home account is immediately
spendable in the prototype; production must not invent spendable money
before replication applies), reversal/freeze/release routing to the
debited account's home region, or authorisation for opening an
`allow_negative` credit account and for the privileged operations
(`fund`, `reverse`, freeze) — all API/platform-layer duties. Hold IDs
are never reusable and hold/idempotency records are retained unbounded
in the prototype (production archives after the settlement window).
Reversing a reversal is allowed by design (reinstatement; each tx can
be reversed once, so undoing a reinstatement means reversing the
reinstatement). `balance_at` for a future seq returns the current
balance. The clock is trusted to be monotonic and pure (not re-enter the ledger); a raising/non-finite clock fails closed as above.

Honest boundary: the core trusts its caller. Who may debit which account
(AuthN/Z per account owner, signed requests), velocity limits (Option 3
machinery), dual-approval for manual compensating entries, signed FX
quotes, PII minimisation (account IDs, not names), encryption at rest/in
transit, audit log of reads, and idempotency-key retention/TTL policy
(unbounded in the prototype by design; production archives after the
settlement window) all live in the API/platform layer in front of it.

### DSA summary

| Structure | Where | Cost |
|---|---|---|
| Hash maps | idempotency, tx index, balances, held totals | O(1) lookup/update |
| Sorted lock acquisition | account locks | deadlock-free by construction |
| Min-heap + lazy deletion | hold expiry | O(log n) insert, amortised sweep |
| Per-account seq list + prefix sums + bisect | statement pages, balance-at-seq | O(log n + page) |
| Bounded deque ring | rejected-attempt audit | O(1), capped memory |
| Largest remainder | splits | O(n log n), exact total |
| Append-only list + hash chain | entries | O(1) append, O(n) verify/reconcile |

## 10. Trade-offs / what I'd revisit

Home-writer trades availability during home outage for correctness — right for money, wrong for likes. If regulators require in-country data residency, home region = account's country, which this design already gives. Next steps before production: real Postgres/Raft integration test, partition/chaos test, formal invariant check (TLA+ sketch), statement reconciliation against a PSP sandbox.

**Key line:** correctness comes from balanced immutable entries + atomic per-account serialisation + idempotency; distribution is contained by giving every account one home writer region.

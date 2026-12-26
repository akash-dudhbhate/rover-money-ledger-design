# Attack Scenario Catalog — Money Ledger

**2,408 distinct scenarios executed** by
`prototype/attack_scenarios.py` (26 Dec 2026), **0 invariant
violations**. A scenario is a distinct combination of categorical
dimensions (input class × account state × timing/clock × failure
mode) with a stated invariant. Changing a seeded random value in
the same template is *not* counted here — that is
`test_option4_fuzz_10k.py` (10,600 seeded generated cases), counted
separately everywhere.

Run: `cd prototype && python3 attack_scenarios.py`
(`--catalog` prints every scenario id + result; exit code non-zero
on any violation). Scenario ids are deduplicated by assertion in
the harness.

Every scenario checks: rejection leaves balances and entries
unchanged; success preserves per-currency zero-sum, no negative
balance/available on non-credit accounts, and `reconcile()` ok; no
exception type outside the documented rejection types escapes.

## Coverage matrix (families × dimensions)

| Family | Dimensions crossed | Scenarios |
|---|---|---:|
| F1 transfer | src-state (8: funded/empty/frozen/held-partial/held-full/credit/system/foreign-home) × dst-state (6) × amount-class (8) | 384 |
| F2 fund | dst-state (6) × clearing-class (9: default/canonical/custom/case-variant/fx-pool/wrong-currency/user/falsy/huge) × amount-class (5) | 270 |
| F3 hold/capture | hold-state (5) × capture-amount (5) × dst-state (6) × src-state (2) | 300 |
| F4 reverse | orig-kind (6: transfer/fund/fee/fx/capture/reversal) × receipt-class (6: honest/forged-entries/forged-txid/other-ledger/subclass-eq/amount-altered) × state (6) | 216 |
| F5 FX | src-state (6) × dst-state (6) × amount-class (6, incl. dust-rate) | 216 |
| F6 idempotency | first-op (6) × second-op (6) × payload (3: same/diff-amount/diff-dst) × client (2) | 216 |
| F7 identifiers | identifier-class (17: NFD/fullwidth/VS/unassigned/private-use/edge-space/reserved/canonical-variant/bidi/zero-width/surrogate/control/huge/empty/punct-only/Cyrillic-twin/normal-unicode) × position (7) | 119 |
| F8 clock | clock-class (11: normal/backwards/forward-jump/raising/NaN/inf/Decimal/str/bool/huge-int/negative-huge) × op (6) × hold-state (4) | 264 |
| F9 tamper/reconcile | tamper-target (20) × ledger-state (5) | 100 |
| F10 concurrency | race-pair (8) × thread-count (2) × contention (2) | 32 |
| F11 boundary arithmetic | split pattern×total (40) + bps×rounding×amount (96) + fx-rate×amount (24) | 160 |
| F12 amount types | op (8) × bad-type (14: zero/negative/over-max/bool/float/NaN/inf/Decimal/Fraction/str/bytes/None/list/evil-int-subclass) | 112 |
| F13 round-11 surfaces | clock-reentry trigger (2) × nested op (4) + audit-monotonic clock patterns (6) + reconcile gaps (5) | 19 |
| **Total** | | **2,408** |

## Results (26 Dec 2026 run)

- Invariant violations: **0**
- Known-residual scenarios: **20** (F9 privileged-state flips —
  `allow_negative`/`frozen`/`home_region` flips and forged audit
  entries are indistinguishable from legit state, so reconcile
  cannot detect them; recorded as residual, not counted as pass
  evidence for tamper detection)
- N/A scenarios: **19** (F9 states with nothing to tamper with,
  e.g. deleting a heap entry when no hold exists)
- Bugs found by the 11 attacker rounds (each reproduced first,
  fixed, regression-tested): identifier impersonation twins,
  invisible/content-free ids, reserved-prefix and
  clearing-lookalike accounts, unbounded reversal tx_id growth,
  receipt-subclass reconcile blindness, re-entrant clock
  deadlock/mutation-during-rejection, audit backdating,
  Entry-subclass statement/receipt reconcile blindness,
  funding-from-FX-clearing semantic gap. The catalog now covers
  those surfaces (F7/F2/F4/F9/F13) with no violations.

## Honest limits

- Scenarios are single-process and in-memory; they do not model
  network partitions, process crashes mid-append, disk durability,
  or a second writer region (see `TESTING.md`).
- F10 races run each combination once per execution (the hand
  suite and earlier stress rounds repeat the hot races); a single
  green run is evidence, not a proof of race-freedom.
- Privileged operations (`fund`, freeze, reversal, opening a credit
  account, caller-supplied FX `dst_amount`) are trusted-caller by
  design; scenarios verify non-privileged paths cannot reach them,
  not that a privileged caller cannot mint.

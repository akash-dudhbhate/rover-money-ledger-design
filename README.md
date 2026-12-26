# Rover Challenge — Cross-Region Money Ledger

[![Tests](https://github.com/akash-dudhbhate/rover-money-ledger-design/actions/workflows/tests.yml/badge.svg)](https://github.com/akash-dudhbhate/rover-money-ledger-design/actions/workflows/tests.yml)

**Double-entry, append-only, one home writer region per account.** Balances are a rebuildable cache; the immutable balanced ledger is truth. No cent is created or lost, retries are idempotent (scoped per client), reversals are verified against the stored
transaction so a forged receipt cannot mint money, and tampering breaks
the hash chain (tested).

> **Proof, one command:** `cd prototype && python3 -m unittest test_ledger test_ledger_security test_ledger_audit_regressions test_option4_fuzz_10k`
> → **10,740 tests pass** (stdlib only: 15 invariant + 30 security/rounding/DSA
> + 95 adversarial-audit regressions + 10,600 seeded generated cases).
> Plus **2,408 distinct attack scenarios** executed by
> `python3 attack_scenarios.py` (categorical combinations, counted
> separately from seeded cases; catalog in `ATTACK-SCENARIOS.md`).
> Benchmarks: `python3 benchmark_ledger.py` and
> `python3 benchmark_db_speed.py` (SQLite model + latency percentiles).
> Testing coverage/evidence: [`TESTING.md`](TESTING.md)

By Akash Dudhbhate. This is Option 4 of the Rover system-design
challenge, built completely as supporting work. The main submission
(Option 2 — 1 TB/Day Webhooks) is in
[rover-webhooks-design](https://github.com/akash-dudhbhate/rover-webhooks-design),
which also holds the combined suite and the requested AI chat history:
[`ai-chat-history.html`](https://github.com/akash-dudhbhate/rover-webhooks-design/blob/main/ai-chat-history.html)
(verbatim, 22 Dec 2026) plus
[`AI-HISTORY-SUPPLEMENT.md`](https://github.com/akash-dudhbhate/rover-webhooks-design/blob/main/AI-HISTORY-SUPPLEMENT.md)
(labelled summary through 25 Dec 2026).
One design per repository, not all in one.

## Contents

- `OPTION4-money-ledger.md` — design: requirements, math, architecture, failure
  table, trade-offs, honest limits.
- `prototype/ledger.py` — stdlib-only logic prototype.
- `prototype/test_ledger.py` — hand-written invariant tests.
- `prototype/test_ledger_security.py` — forged-receipt reversal, freeze,
  hold expiry/capture, fees, largest-remainder splits, FX-rate rounding,
  statement index, HMAC chain.
- `prototype/test_ledger_audit_regressions.py` — adversarial-audit
  regressions (system account named as source minting money, hold-id
  race, capture-after-expiry, regex-newline bypass, index tamper,
  frozen FX-clearing debit bypass, clearing-name poisoning,
  half-opened-account race, int/str subclass type confusion reversing
  transfer direction / impersonating accounts, reconcile blind to
  idempotency/reversed/system-flag/heap tamper, failed FX creating
  clearing accounts, FX-to-own-clearing burn, fingerprint/reversal
  semantic tamper, captured-hold reactivation, lock/audit aliasing,
  reconcile false-tamper under concurrent holds/freeze/audit,
  clearing-name length-cap bypass, aggregate held-total cap,
  NFD/fullwidth/invisible identifier impersonation, reserved-prefix
  and clearing-lookalike accounts, unbounded reversal tx_id growth,
  receipt-subclass reconcile blindness, re-entrant clock
  deadlock/mutation-during-rejection, audit backdating,
  Entry-subclass statement/receipt reconcile blindness,
  funding-from-FX-clearing semantic gap).
- `prototype/test_option4_fuzz_10k.py` — 10,000+ generated
  property/fuzz tests, seeded and deterministic.
- `prototype/attack_scenarios.py` — 2,408 distinct attack scenarios
  (13 families, categorical matrix) executed with invariant checks.
- `prototype/benchmark_ledger.py` — throughput benchmark.
- `prototype/benchmark_db_speed.py` — SQLite store-model DB-speed +
  latency percentiles (not production DB proof; see `TESTING.md`).
- `TESTING.md` — company-style testing coverage, evidence, limits.
- `ATTACK-SCENARIOS.md` — scenario catalog / coverage matrix.
- `docs/` — documentation index, branching, project board, roadmap.

## Project

- Branches: `main` stable/protected, `dev` integration, short-lived
  `feature/*` / `fix/*` / `docs/*` via PR — [`docs/branching-and-releases.md`](docs/branching-and-releases.md)
- Tracking: GitHub Projects board, labels, milestones, issue and
  comment conventions — [`docs/project-board.md`](docs/project-board.md)
- Contributing: [`CONTRIBUTING.md`](CONTRIBUTING.md) ·
  Security: [`SECURITY.md`](SECURITY.md) ·
  Conduct: [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) ·
  Changelog: [`CHANGELOG.md`](CHANGELOG.md)

Honest reading: the tests prove the logic is correct and cheap —
not production capacity against real infrastructure. See
[`docs/roadmap.md`](docs/roadmap.md) for what real-infra evidence
would come next.

## License

[MIT](LICENSE) © 2026 Akash Dudhbhate.

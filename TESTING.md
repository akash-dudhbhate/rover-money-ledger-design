# Testing — Cross-Region Money Ledger Prototype

Evidence as of 26 Dec 2026, all local, stdlib only. This is a
single-process logic prototype: results prove logic/invariant
behaviour and local cost, **not** production capacity, durability,
or distributed correctness. Statuses: **done** (executed, evidence
below) · **not applicable** (no such surface) · **not proven**
(partial/local equivalent only) · **not run** (tool/infra
unavailable, closest equivalent noted).

## Headline numbers

| Suite | Count | Command | Result |
|---|---:|---|---|
| Hand-written tests (invariant 15 + security 30 + audit regressions 95) | 140 | `cd prototype && python3 -m unittest test_ledger test_ledger_security test_ledger_audit_regressions` | OK |
| Seeded generated cases (14 factory templates, `BASE_SEED + index`) | 10,600 | `python3 -m unittest test_option4_fuzz_10k` | OK |
| Full suite (above combined), run twice for flake check | 10,740 | `python3 -m unittest test_ledger test_ledger_security test_ledger_audit_regressions test_option4_fuzz_10k` | OK, OK |
| Distinct attack scenarios (categorical matrix, `ATTACK-SCENARIOS.md`) | 2,408 | `python3 attack_scenarios.py` | 0 invariant violations |
| Line coverage of `ledger.py` (hand tests only, stdlib `trace`) | 92.3% | trace harness over the 140 hand tests | 1,226 / 1,328 executable lines |
| Mutation-style checks (guard-removal mutants vs hand suite) | 11/12 killed | 12 targeted mutants, full hand suite each | 1 equivalent survivor (below) |

Seeded generated cases and distinct scenarios are counted
separately on purpose: the former vary values inside 14 templates
(variant = `j % k`), the latter cross categorical dimensions.

## Coverage by testing type

| Type | Status | Evidence / why |
|---|---|---|
| Unit | done | 140 hand tests over every public operation and helper (`split_amount`, `bps_fee`, FX rate) |
| Component | done | Ledger core as one component; hold/capture, FX clearing, reversal, reconcile exercised as interacting units |
| Integration | not proven | No DB/network/API layer exists to integrate with; SQLite schema model in `benchmark_db_speed.py` is the closest equivalent |
| Contract | done (local) | Documented rejection types, idempotency semantics, receipt shape pinned by tests; no external API contract exists |
| System / E2E-equivalent | not proven | End-to-end money flows (fund→hold→capture→reverse, FX, fee) run in-process; no deployed system, regions, or replication to test against |
| Regression | done | 95 audit-regression tests, each pinning a reproduced bug; new bugs get a failing repro first |
| Smoke | done | Full-suite command above; benchmarks assert reconcile ok |
| Acceptance | not proven | Design-doc invariants (zero-sum, no mint, idempotent retry, frozen/held rules) are the acceptance criteria and are tested; no stakeholder UAT |
| Exploratory | done | 11 attacker rounds 26 Dec (see changelog) + prior audits; charters = surfaces in `ATTACK-SCENARIOS.md` |
| Property-based | done | Random op-sequence invariant test (zero-sum, no negative available, reconcile) + 700 seeded random-walk cases |
| Fuzz | done | 10,600 seeded generated cases, deterministic per-case seed, reproducible by test name |
| Mutation | done (style) | 12 guard-removal mutants: 11 killed. Survivor: removing the `open_account` reserved-prefix check — equivalent mutant, `_open` defence-in-depth still rejects. No mutation tool installed; hand-targeted mutants are the equivalent |
| Pairwise / combinatorial | done | 2,408-scenario categorical matrix (13 families), deduplicated ids |
| Boundary / equivalence / negative | done | F11/F12 scenario families; amount/id/key caps, int64 headroom, dust FX, rounding modes |
| Concurrency / race / deadlock | done (local) | F10 races, capture-vs-release ×200 and double-capture ×100 stress, opposite-direction transfers, reconcile-under-writes with 0 false alarms; single-process threads only |
| Idempotency / replay | done | F6 cross-op matrix, same-key races, conflict/duplicate/other-client, failed attempts never consume keys |
| Failure / chaos | not proven | Broken/raising/backwards/huge clocks, forged receipts, tampered state tested; no process-kill, disk-failure, or partition testing (no such infra in prototype) |
| Recovery / restore | not proven | Balance rebuild from entries + reconcile tested; no persistence layer, so no backup/restore to test |
| Migration / rollback | not applicable | No schema/persistence; reversal tx_id format change is in-memory only and noted in changelog |
| Performance benchmark | done | Below; noisy shared VM, single runs — order-of-magnitude only |
| Load / stress | done (local) | 20k sequential + concurrent opposite transfers; 20k holds/accounts capacity probe |
| Spike / soak | not run | No long-running service; a soak would only re-measure the same in-process loop. Reconcile-under-load starvation observed and noted as trade-off |
| Scalability / capacity | not proven | O(1)/O(log n) paths measured locally (available, statement bisect); unbounded entries/idempotency/hold retention is documented, production archival untested |
| Database speed | done (model) | SQLite harness below; explicitly not Postgres/Redis/Kafka proof |
| Static analysis / lint | not run | No ruff/flake8/pylint installed and no installs performed; `python3 -m py_compile` on all modules passes |
| Type checks | not run | No mypy/pyright installed; exact-type runtime validation is tested instead (type-confusion families) |
| SAST / secrets / dependency | done (equivalent) | No bandit/semgrep/pip-audit installed. Grep scan: no `eval`/`exec`/`pickle`/`subprocess`/`shell=True`, no hardcoded secret patterns; imports are stdlib-only, so no third-party dependency surface |
| Security (STRIDE/abuse) | done (local) | Threat model = design doc §9 + `SECURITY.md`; spoofing (identifier twins, receipt forgery), tampering (chain/reconcile/HMAC), repudiation (audit ring), information disclosure (bounded audit detail), DoS (caps, bounded audit/split), privilege escalation (system-source guards) all attacked in rounds/scenarios |
| AuthN/AuthZ | not applicable | By design the core trusts its caller; production API layer must authenticate/authorise. Privileged ops (`fund`, freeze, reverse, credit-account opening, FX quote) are documented boundary, not tested as auth |
| Injection / encoding | done | Unicode normalisation/invisible-char/reserved-name families; JSON hash payload; no SQL/string-format query surface in `ledger.py` |
| DoS / resource exhaustion | done (local) | Caps on amounts/ids/keys/weights/audit; quadratic reversal-id growth found and fixed; unbounded retention documented |
| Timing / token / crypto | not proven | HMAC chain + `compare_digest` tested; no timing-side-channel measurement, no token/session surface |
| Audit-log tampering | done | Bounded ring, sanitised timestamps/detail, reconcile validates audit shape; ring eviction under privileged flood is a known residual |
| Replay | done | Idempotency + double-capture/reversal families |
| Privilege escalation | done | System accounts cannot be named as source on any caller path (F1/F3/F5) |
| Data integrity / reconciliation | done | F9 tamper matrix; semantic fingerprint/reversal/hold-binding checks; known indistinguishable privileged-state residuals listed in `ATTACK-SCENARIOS.md` |
| Privacy / PII | not proven | Account ids are caller-chosen (design says ids, not names); no PII handling/logging policy exists to test |
| Dependency / supply chain | done (equivalent) | Stdlib only, no installs; CI uses pinned major action versions |
| Compatibility | not proven | CI matrix Python 3.11/3.12 defined in `.github/workflows/tests.yml`; locally verified on 3.12.3 only (CI not run from here) |
| Observability / logging / metrics | not proven | Bounded audit ring of rejections exists and is tested; no metrics/tracing/alerting in prototype |
| CI reproducibility | done (local) | One stdlib command, deterministic seeds; workflow file present, not executed remotely in this audit |
| UI / browser / accessibility / localization | not applicable | No UI or user-facing text surface; identifier unicode handling is tested as security, not localization |

Summary: **done 26 · not applicable 3 · not proven 10 · not run 3**
(lint, type-check, spike/soak — tools/infra unavailable, equivalents
above). Nothing in "done" claims production/distributed proof.

## Benchmarks (26 Dec 2026, shared VM — indicative only)

`python3 benchmark_db_speed.py` — SQLite model: 1,000 accounts,
100,000 entries, 50,000 idempotency rows, 15.9 MB file, WAL:

| Operation | p50 | p95 | p99 | Throughput |
|---|---:|---:|---:|---:|
| SQLite point lookup account (PK) | 0.005 ms | 0.005 ms | 0.014 ms | ~180k ops/s |
| SQLite idempotency lookup (PK) | 0.006 ms | 0.008 ms | 0.015 ms | ~162k ops/s |
| SQLite statement page (index, 50 rows) | 0.049 ms | 0.089 ms | 0.118 ms | ~17k ops/s |
| SQLite balance rebuild SUM (index) | 0.049 ms | 0.094 ms | 0.106 ms | ~18k ops/s |
| SQLite balanced 2-leg tx (update+insert+idem+commit) | 0.059 ms | 0.109 ms | 0.197 ms | ~14k ops/s |
| Ledger transfer (append+hash+idem, in-process) | 0.032 ms | 0.052 ms | 0.080 ms | ~27k ops/s |
| Ledger balance() / available() | 0.002 ms | 0.002 ms | 0.003 ms | ~556–595k ops/s |
| Ledger statement page + balance_at | 0.003 ms | 0.005 ms | 0.008 ms | ~280k ops/s |
| Ledger reconcile over 40,200 entries | — | — | — | ~914 ms total (O(n) semantic check, holds tx lock) |

`python3 benchmark_ledger.py`: 20,000 sequential transfers
~20k tx/s; 4,000 concurrent opposite-direction ~17k tx/s, no
deadlock; `available()` ×20,000 with 5,000 active holds 0.027 s.

Honest label: local SQLite + in-process logic only. **Not**
production Postgres/Redis/Kafka proof — no replication, consensus,
network, fsync policy, or cross-region latency is measured, and
SQLite WAL/`synchronous=NORMAL` is not a durability claim.

## Known weak spots in the suite itself

- Seeded fuzz is 14 templates with variant cycling; most of the
  10,600 cases differ only in amounts/names. Treat the count as
  regression breadth, not 10,600 distinct behaviours.
- Some hand tests bundle many assertions in one method (count
  understates checks: ~457 `self.assert*` calls in hand tests).
- `test_audit_log_bounded_and_records_rejections` previously never
  checked the bound; strengthened 26 Dec to flood past the cap.
- Concurrency tests are timing-dependent by nature; the suite was
  run twice green, which is flake evidence, not proof.
- Coverage is line coverage from hand tests only; branch coverage
  and fuzz-inclusive coverage were not measured (no coverage tool
  installed; stdlib `trace` equivalent used).

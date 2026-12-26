# Changelog

All notable changes to this repository are recorded here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions are submission milestones, tagged on `main`.

## [Unreleased] — on `dev`

### Fixed / hardened (eleventh adversarial bug-finder audit, 26 Dec 2026)
- **Re-entrant clock deadlock / mutation during rejection:** a clock
  callable that called back into the ledger deadlocked `capture_hold`
  (nested `release_hold` took an account lock the capture already
  held) and mutated balances during a frozen transfer's rejection
  (nested disjoint transfer succeeded inside the audit-record clock
  call). Nested public calls from inside a clock call now raise
  `LedgerError` in the clock, which existing clock-call sites treat
  as a broken clock (fail closed / audit ts `None`), preserving the
  outer operation's outcome. Clock must still be monotonic for hold
  expiry; audit timestamps are now clamped append-order monotonic
  (a backwards clock previously backdated audit records
  2000 → 1000 → 500, and broken-clock `None` entries reset the
  clamp), and `reconcile()` flags decreasing audit timestamps.
- **`reconcile()` blind to Entry-subclass elements:** stored receipt
  `entries` and the per-account statement index were compared with
  `==` only, so an `Entry` subclass with lying `__eq__` reconciled
  ok while replays/statements displayed forged amounts (999,999).
  Exact `Entry` type now required for both (tx index already had it).
- **`reconcile()` blind to funding from the FX clearing:** a funding
  tx sourced from `__fx_clearing_<cur>__` — a state `fund()` can
  never create — reconciled ok. The funding fingerprint check now
  mirrors `fund()`'s canonical-name rule (custom clearings remain
  legitimate).
- Surfaces attacked with no bug found: FX rounding-residual
  conservation (exhaustive small rates), partial capture + release
  remainder, reversal of fee/FX/capture legs, idempotency-key reuse
  across operation types, freeze during active hold (capture
  blocked, expiry/release still free), currency-code edges,
  hash-chain truncation/reorder, int64 balance/held caps,
  reconcile under mixed legitimate concurrency (3 stress trials,
  0 false alarms).
- 6 more regression tests and 19 more attack scenarios (new F13
  family); suite is now **10,740 tests** (140 hand-written +
  10,600 seeded generated), plus 2,408 distinct attack scenarios
  executed by `prototype/attack_scenarios.py` (counted separately;
  see `ATTACK-SCENARIOS.md`, `TESTING.md`).

### Fixed / hardened (sixth adversarial bug-finder audit, 26 Dec 2026)
- **Identifier impersonation twins:** an NFD `café`, fullwidth
  `＿＿clearing_INR＿＿`, variation-selector/unassigned/private-use
  suffixes and edge-space/content-free account ids all opened as
  distinct accounts displaying as another identity. Identifiers now
  require NFKC form, reject invisible/unassigned/private-use
  codepoints and edge spaces (idempotency keys exempt), and account
  ids must contain a letter/digit.
- **Reserved-namespace and clearing lookalikes:** user accounts
  could take `__clearing_INR`/`__alice`; `fund()` accepted
  `__CLEARING_INR__`/`__clearing_inr__` (fragmenting the clearing
  pool) and `__fx_clearing_INR__` (draining the FX pool). The `__`
  prefix is system-only and canonical clearing names must use the
  exact spelling, in `fund()`, clearing creation and `reconcile()`.
- **Unbounded reversal tx_id growth:** `rev-rev-…` ids were
  quadratic in stored bytes (16.8 MB after 2,043 reversals),
  crossed reconcile's cap so legit state reported tamper, and made
  a legit tx un-reversible as "forged". Reversing a reversal now
  mints bounded `rev2-<digest>`; reconcile re-derives it from the
  fingerprint. (Pre-fix in-memory chains are not migrated; the
  prototype has no persistence.)
- **`reconcile()` receipt-subclass blindness:** stored receipt
  `entries`/`idempotency_key` were compared with `==` without
  exact-type checks, so lying-`__eq__` subclasses reconciled ok.
  Exact types now required; prefix balances also capped mid-history.
- 14 more regression tests; suite is now **10,734 tests**
  (134 hand-written + 10,600 seeded generated), plus 2,389 distinct
  attack scenarios executed by `prototype/attack_scenarios.py`
  (counted separately; see `ATTACK-SCENARIOS.md`, `TESTING.md`).

### Fixed / hardened (fifth adversarial bug-finder audit, 25 Dec 2026)
- **`reconcile()` false-alarmed tamper under legitimate
  concurrency:** hold/release/expiry/freeze mutated derived state
  (holds, held totals, expiry heap, frozen flag, audit ring)
  without the tx lock, and reconcile iterated the live audit deque,
  so a concurrent reader could observe a half-inserted hold or a
  mutating deque and report tamper on a healthy ledger (reproduced
  under stress: false within seconds, final state clean). All
  state mutations are now tx-serialised (hold keeps a preliminary
  account-lock check, then rechecks + inserts under tx) and
  reconcile snapshots the audit ring under its lock. This also
  closes a freeze landing mid-FX-clearing-creation and failing the
  FX after creating both clearing accounts.
- **Custom clearing name bypassed the identifier cap:**
  `fund(clearing="__" + 5,000 chars + "__")` created a system
  account past `MAX_ID_LEN` — unbounded id stored in every
  entry/hash payload, and `reconcile()` then flagged the
  legitimately-created state as tampered. Length is now capped
  before the reserved-name regex (and defended in `_open`); a
  256-char name still works, key unconsumed on rejection.
- **`reconcile()` blind to system-account home/canonical
  tamper:** flipping a clearing's `home_region` reconciled ok
  while `fund()` then failed `WrongRegion` forever, and a
  canonical clearing name created for the wrong currency (poisoned
  funding) was not checked. Both invariants now checked.
- **Aggregate held total could pass the balance cap:** a credit
  (`allow_negative`) account could stack `MAX_AMOUNT` holds until
  `held_total` exceeded `MAX_BALANCE`/int64 headroom and could
  never fully capture. Hold creation now caps the aggregate
  (hold id unconsumed on rejection) and reconcile checks it.
- 6 more regression tests (deterministic pause mid-hold-insert and
  mid-FX-creation, concurrency stress, cap boundaries); suite is
  now **10,720 tests**.

### Fixed / hardened (fourth adversarial bug-finder audit, 25 Dec 2026)
- **FX to its own clearing burned money:** `fx_transfer` to
  `__fx_clearing_USD__` (once that account existed) netted the
  clearing debit and destination credit to zero on the same account
  — src debited, nobody credited, receipt showing a `+dst_amount`
  leg. Now rejected + audit-logged, key unconsumed; FX to a
  different system account (clearing repayment) still works.
- **`reconcile()` blind to semantic tamper:** it checked that
  idempotency records exist but not that a fingerprint describes
  its tx (tampering the amount made a different-amount replay
  return the original receipt as a duplicate while the honest
  replay conflicted), that reversal legs negate the original, that
  a captured hold stays captured (reactivating it + held total
  allowed a second capture), that prefix balances never overdrew /
  final balances respect the cap / held ≤ non-credit balance, or
  that locks/audit/clock/containers were unaliased (a shared
  account lock deadlocked the next transfer; a plain-Lock tx lock
  deadlocked `reconcile()` itself via `verify_chain`; an unbounded
  audit list dropped the ring cap and a `None` audit masked the
  real rejection with `AttributeError`). All now checked with
  exact types; reconcile/verify report `False` on garbage or
  deleted state, never raise or hang.
- **Pre-validation `__eq__` / forged Entry equality:** a non-str
  src/dst/fee_account's `__eq__` ran (and crashed with its own
  exception) before type validation in transfer/fee distinctness
  checks; an `Entry` subclass — or subclass field — with
  `__eq__ == True` made a fabricated receipt compare equal to the
  stored tx in `reverse()`. Distinctness is now exact-str guarded
  and receipt entries require exact `Entry`/field types.
- **Raising clock crashed sweep-touching ops** with the clock's own
  exception, unlike a non-finite clock which fails closed. Sweep
  now fails closed (holds stay reserved), capture of an expiring
  hold raises `LedgerError`, hold-with-expiry raises `ValueError`.
- 12 more regression tests (9 fail and 1 hangs on the pre-fix code,
  2 pin legitimate FX-to-system / all-operation-forms state against
  false positives); suite is now **10,714 tests**.

### Fixed / hardened (third adversarial bug-finder audit, 25 Dec 2026)
- **Type-confusion direction reversal / impersonation:** validation
  used `isinstance`, so an `int` subclass with lying comparison
  dunders and a negative actual value passed amount checks and
  debited the *destination* (bypassing its frozen/held checks) in
  transfer/fee/FX/hold, and a `str` subclass with lying
  `__hash__`/`__eq__` impersonated another account/client/hold in
  dict lookups while its own value was written into entries, and
  spoofed the transfer-kind allowlist (`"funding"` equalling
  `"transfer"`). Amounts, ids, keys, currencies, kinds, timestamps
  and paging args now require exact `int`/`str`/`float` types.
- **`reconcile()` blind to derived-state tamper:** it verified
  entries/indexes/caches but not idempotency records (deletion let a
  retry double-apply after an intervening tx), the reversed set,
  account meta invariants (flipping a clearing's `system` flag
  re-enabled minting while reconcile said ok), hold records/expiry
  heap (deleting a heap entry stuck held funds forever; a garbage
  `expires_at` crashed the sweep), or per-account aux key sets
  (missing held/lock entries passed reconcile, then `KeyError`).
  `_entries` tampered to a tuple also verified ok, then append
  crashed. Reconcile/verify now check all of these with exact types
  and still never raise on garbage state.
- **Failed FX created clearing accounts:** insufficient-funds,
  conflicting, wrong-region, frozen-clearing and overflow FX all
  created both fx clearings as a side effect (the `fund()` conflict
  case was fixed in round 2; FX was not). FX now pre-validates under
  existing-account locks before creating clearings; a doomed
  overflow `fund()` likewise creates no custom clearing, and a
  falsy explicit `clearing` (`""`/`[]`/`0`) is rejected instead of
  silently substituting the default source.
- `split_amount` materialised `list(weights)` before its 10,000 cap,
  so an unbounded generator/range bypassed the cap's memory bound;
  consumption is now capped at 10,001 items. Audit-log timestamps
  from a broken clock are sanitised (a huge string/int was stored
  verbatim per entry). `reverse()` snapshots receipt fields once (a
  flipping `tx_id` property recorded the wrong tx as reversed,
  allowing a second reversal; a raising property leaked its
  exception), and the receipt tx_id cap is 8192 so long reversal
  chains (`rev-rev-…`) stay reversible past ~58 rounds.
- 13 more regression tests (12 fail on the pre-fix code, 1 pins
  legitimate derived state against false positives);
  suite is now **10,702 tests**.

### Fixed / hardened (second adversarial bug-finder audit, 25 Dec 2026)
- **Frozen FX clearing still debited:** `fx_transfer(_rate)` checked
  only the source account, so freezing `__fx_clearing_USD__` (kill
  switch) did not stop FX debiting it. The dst-currency clearing leg
  is now freeze-checked like every other debit.
- **Clearing-name poisoning:** `fund()` accepted any reserved clearing
  name, so funding an INR account via `__clearing_USD__` created that
  name as an INR system account and permanently broke USD funding/FX.
  Canonical clearing names for a different currency are now rejected,
  and a fund replay/conflict no longer creates a clearing account.
- **Half-opened account race:** `_open` inserted `_accounts` before the
  per-account lock/balance/indexes; a concurrent balance/transfer/
  freeze raised `KeyError`. Aux state is now inserted first (account
  last) under the tx lock, so reconcile never sees a half-opened
  account either.
- Lone-surrogate / zero-width / line-separator identifiers rejected
  (surrogate idempotency keys crashed tx-id UTF-8 encoding);
  `expires_at=10**400` no longer raises `OverflowError`; unhashable
  `kind`, non-iterable `split_amount` weights and non-callable clock
  raise `ValueError`; a raising/broken clock cannot mask the real
  ledger error or free held funds.
- `reconcile()`/`verify_chain()` report `False` (never raise) on
  garbage entry/hold/account state and detect float-tampered
  balance/held caches (`100.0 == 100`) and meta/hold type tamper.
- 24 more regression tests (13 fail on the pre-fix code, 11 pin
  negative behaviour: cross-op idempotency conflicts, bad amounts
  everywhere, failed attempts never consuming keys, overflow
  atomicity, held-funds reversal, FX-rate replay/rounding);
  suite is now **10,689 tests**.

### Fixed / hardened (adversarial bug-finder audit, 25 Dec 2026)
- **Money-minting hole:** a reserved clearing/system account could be
  named as the source of `transfer` / `transfer_with_fee` /
  `fx_transfer(_rate)` / `hold`+capture. Clearing is `allow_negative`,
  so the debit always succeeded and created money, contradicting the
  design claim. System accounts may now be debited only by privileged
  internal legs (funding, FX clearing, verified reversal); `fund()`
  into a system account is also rejected, and freezing a system
  account now actually blocks its debits (kill switch).
- Regex `$` trailing-newline bypass (`"INR\n"` currency,
  `"__clr__\n"` clearing) closed with `\A…\Z`; C1/bidi controls
  rejected in identifiers.
- Hold-id race across two accounts (check-then-insert was serialised
  only by the per-account lock; second insert overwrote the first and
  leaked `held_total`) fixed with atomic insert; capture re-checks
  hold expiry inside the lock (TOCTOU); already-expired holds rejected.
- `bps_fee(0.0/False, …)` returned a float/bool fee — exact int check;
  `split_amount` weight/count caps; forged-receipt shape caps and
  audit-detail length cap (ring capped entries, not bytes).
- `reconcile()` now also verifies the statement/prefix/tx indexes
  against the entries (index tamper previously reported ok) and never
  raises on tampered field types.
- 20 regression tests (`test_ledger_audit_regressions.py`, also in CI);
  suite is now **10,665 tests**.

### Fixed / hardened (audit pass)
- Restored the design doc + prototype into this pack (README/CI referenced
  files that were missing locally).
- Reversal now verifies the receipt against the stored transaction and
  cannot overdraw: a forged receipt previously minted/stole money, and
  reversing after the credit was spent forced a negative balance.
- `fund()` uses per-currency clearing accounts (multi-currency funding
  previously failed) and rejects a user account as the clearing source
  (previously drained it); reserved `__name__` accounts cannot be
  pre-opened; transfer `kind` is an allowlist (no funding/reversal spoof).
- Idempotency keys scoped per client; amount/identifier/key caps
  (int64 headroom); FX/hold home-region checks; atomic append
  (validate-before-mutate); concurrent reads cannot false-report tamper.
### Added
- Hold expiry (min-heap) + capture, account freeze, atomic fee transfers,
  largest-remainder `split_amount`, `bps_fee` rounding modes,
  `fx_transfer_rate` (rational rate, floored, remainder reported, dust
  rejected), per-account statement pagination + balance-at-seq (bisect +
  prefix sums), optional HMAC hash chain, bounded rejected-attempt audit
  log. Held totals are O(1) per account instead of scanning all holds.
- 30 security/rounding/DSA tests; suite is now **10,645 tests**
  (README previously said 10,600; the real count was 10,615).

- Professional repository structure: issue/PR templates, CI workflow,
  contributing/security/conduct docs, `docs/` index, branch and
  project-board conventions.

## [1.0.0] — 2026-12-22

### Added
- Option 4 design (`OPTION4-money-ledger.md`) with tested stdlib-only prototype.
- 10,600 tests pass, including 10,000+ generated property/fuzz
  cases (seeded, deterministic), plus benchmark.

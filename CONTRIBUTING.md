# Contributing

Thanks for looking. This repository is a system-design submission with
tested prototypes; the bar is simple: **every claim is either proved by
a test, derived by shown math, or labelled as an assumption.**

## Branch model

| Branch | Purpose | Who merges |
|---|---|---|
| `main` | Stable, submission-ready. Always green. | Maintainer, via release PR from `dev` |
| `dev` | Integration branch for the next change set. | Maintainer, via PR |
| `feature/<short-name>` | One issue / one scenario. | Author opens PR into `dev` |
| `fix/<short-name>` | Bug fix with a regression test. | Author opens PR into `dev` |
| `docs/<short-name>` | Documentation-only change. | Author opens PR into `dev` |

Rules: no direct pushes to `main`; PRs into `main` come only from
`dev` (release) or a `fix/*` hotfix. See
[`docs/branching-and-releases.md`](docs/branching-and-releases.md).

## Workflow

1. Open or pick an issue (templates: bug, feature, design question).
   State the invariant or scenario first, code second.
2. Branch from `dev`: `feature/<issue-number>-<short-name>`.
3. Write the failing test first for any behaviour change.
4. Run the full suite before pushing:

   ```bash
   cd prototype && python3 -m unittest
   ```

5. Open a PR into `dev` using the PR template; include the test report.
6. Review comments are resolved in the thread, not by force-pushing
   over them silently. Squash-merge keeps `dev` history readable.

## Code standards

- Python standard library only in `prototype/` — zero installs is a
  feature; a reviewer must be able to verify in one command.
- Docstrings on public classes/functions: contract, invariants,
  complexity where it matters.
- Comments explain **why** (a race, a clock assumption, a security
  boundary), never restate what the next line obviously does.
- Validate inputs at the boundary; reject non-finite numbers, empty
  keys and oversize payloads explicitly rather than crashing later.
- Constant-time comparison for signatures/secrets (`hmac.compare_digest`).
- Generated/property tests must be seeded and deterministic; each
  generated case is its own unittest method so failures name the case.

## Design-doc standards

- Numbers are derived in the doc (show the arithmetic), not asserted.
- Facts, assumptions and trade-offs are labelled as such.
- A failure table entry needs: failure, detection, behaviour, recovery.
- Honest limits beat impressive claims: if it is not production
  evidence, say so in the same paragraph.

## Issues, comments and discussion

- Concrete defect or scenario → issue, with reproduction.
- Open-ended trade-off debate → GitHub Discussions.
- Review comments: be specific, cite the line/invariant, suggest the
  test that would settle it. See
  [`docs/project-board.md`](docs/project-board.md) for labels, board
  columns and comment etiquette.
- Security problems: never a public issue — see
  [`SECURITY.md`](SECURITY.md).

## Commit messages

Imperative, scoped, honest about scope:

```
fix(ledger): reject double reversal creating money
test(rate-limiter): 10k generated GCRA clock-skew cases
docs(design): derive dedupe window from retry horizon
```

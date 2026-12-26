# Branching and releases

A small, strict model — the same in all four Rover repositories.
It exists so `main` is always the version you would hand to a
reviewer, and work-in-progress never mixes into it.

## Branches

| Branch | Lifetime | Merges into | Rule |
|---|---|---|---|
| `main` | permanent | — | Protected. Release PRs from `dev` and hotfix PRs only. Always green, always tagged at submission milestones. |
| `dev` | permanent | `main` (release) | Integration. Every change lands here first via PR with passing CI. |
| `feature/<issue>-<name>` | short | `dev` | One issue, one scenario. Deleted after merge. |
| `fix/<issue>-<name>` | short | `dev` (or `main` if hotfix) | Must include a regression test that failed before the fix. |
| `docs/<name>` | short | `dev` | Documentation only; still a PR so wording gets reviewed. |
| `release/<version>` | short, optional | `main` + back to `dev` | Only if a release needs stabilisation separate from ongoing work. |

## Flow

```
feature/* ──PR──▶ dev ──release PR──▶ main ──▶ tag vX.Y.Z
fix/* ──────PR──▶ dev        ▲
fix/* (hotfix) ──PR──────────┘  then merge main back into dev
```

1. Branch from `dev`, never from `main` (hotfix excepted).
2. PR into `dev`: template filled, CI (`Tests` workflow) green,
   review comments resolved in-thread.
3. Squash-merge into `dev`; delete the branch.
4. Release: PR `dev` → `main`, update `CHANGELOG.md`, merge,
   tag `vMAJOR.MINOR.PATCH` on `main`, publish a GitHub Release
   with the changelog entry as notes.

## Protection rules (GitHub settings, per repo)

- `main`: require pull request before merging; require status
  checks (`Tests / unittest`); require branches up to date;
  block force-pushes and deletions; no direct pushes, admin included
  where the plan allows.
- `dev`: require pull request; require status checks; block
  force-pushes.
- Default branch stays `main` so visitors and reviewers land on the
  stable submission, not work-in-progress.

## Versioning

Submission milestones, not library releases:

- `v1.0.0` — submitted state (design + prototype + tests + history).
- `v1.1.0` — additive hardening (new scenario covered, docs expanded).
- `v1.0.1` — correction (bug fix, wrong number fixed) with test.
- A breaking change to a stated contract bumps the major version and
  is called out in the changelog and design doc.

## Commit hygiene

Imperative subject, scope in parentheses, body explains *why* when
the diff does not: `fix(ledger): reject double reversal`,
`docs(design): derive dedupe window from retry horizon`.
No generated files, secrets or personal data in any commit — the
`.gitignore` covers the common cases, review covers the rest.

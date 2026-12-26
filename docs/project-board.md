# Project board, issues and comments

How work is tracked in GitHub Projects, Issues and Discussions —
the same setup in each of the four Rover repositories, so a reviewer
sees organised work, not a file dump.

## Project board (GitHub Projects)

One board per repo, named e.g. `Rover — Webhooks (Option 2)`.
Columns (Status field):

| Column | Meaning | Entry rule |
|---|---|---|
| 📥 Backlog | Ideas, scenarios, hardening candidates | Issue exists with problem stated |
| 🔍 Triage | Being scoped: invariant, cost, proof plan | Maintainer labelled it |
| 📋 Ready | Scoped, test plan written, can start | Acceptance test named in issue |
| 🚧 In progress | Branch open, PR linked | `feature/*` or `fix/*` branch exists |
| 👀 In review | PR into `dev`, CI running, comments open | PR linked to issue |
| ✅ Done | Merged to `dev`; released when it reaches `main` | CI green + review resolved |

Useful fields: `Priority` (P0 invariant break → P3 polish),
`Option` (1–4, on a combined board), `Type` (bug / feature /
design / docs / test). Views: board by Status; table by Priority;
roadmap by milestone.

## Labels

| Label | Use |
|---|---|
| `bug` | Invariant or contract broken (template default) |
| `enhancement` | New capability or scenario (template default) |
| `design` | Trade-off / architecture question (template default) |
| `question` | Needs an answer, not yet a change |
| `security` | Security-relevant; details stay private (see SECURITY.md) |
| `tests` | Test coverage / generated-case work |
| `docs` | Documentation only |
| `performance` | Benchmark or capacity claim to verify |
| `good first issue` | Small, well-scoped, test plan already written |
| `wontfix` | Decided against, with reasoning recorded in the issue |

## Milestones

- `v1.0.0 — submission` (closed at submit): design, prototype,
  10,000+ tests per option, chat history, repo structure.
- `v1.1.0 — real-infra evidence`: the roadmap items that replace
  fakes with real Kafka/Redis/DB measurements.
- `Hardening`: adversarial scenarios from review comments.

## Issues

Templates enforce the shape: bug (invariant + reproduction),
feature (problem + proof plan), design question (section + scenario
+ evidence). Blank issues are disabled; security goes private;
open debate goes to Discussions. Every issue states how completion
will be *proved* — a test, a benchmark, or derived math.

## Comments and review etiquette

- **Issue comments:** add evidence, not volume. A reproduction, a
  seed value, a measured number or a reference moves an issue;
  "+1" does not. Update the issue when scope changes instead of
  burying the change in a long thread.
- **PR review comments:** point at the line and the invariant;
  suggest the test that would settle the disagreement. Author
  resolves threads only after the fix or a reasoned reply — never
  silently.
- **Code comments:** explain *why* (race, clock, security boundary,
  complexity), never restate the code. Docstrings state the
  contract; section banners separate concerns in larger modules.
- **Tone:** critique the design as hard as the evidence warrants,
  people with respect — see `CODE_OF_CONDUCT.md`.
- **Closing:** close with the proof linked (commit, test name,
  benchmark output), or the wontfix reasoning. No silent closes.

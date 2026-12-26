## Summary

<!-- What changed and why, in 2-3 sentences. Link the issue: Closes #__ -->

## Type of change

- [ ] Bug fix (invariant was broken)
- [ ] New scenario / hardening
- [ ] Design doc correction
- [ ] Tests only
- [ ] Refactor (no behaviour change)

## Invariant check

<!-- Which invariant does this protect or change? If behaviour changed,
     state the before/after contract explicitly. -->

## Test report

```bash
cd prototype && python3 -m unittest
```

- Result:
- New tests added (name them; a fix needs a test that failed before it):

## Checklist

- [ ] Targets `dev` (not `main` directly), unless it is a release/hotfix PR
- [ ] No secrets, tokens, personal data or generated files committed
- [ ] Docs updated if the design or contract changed
- [ ] Comments explain *why*, not *what* the code already says

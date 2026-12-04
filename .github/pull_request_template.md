<!-- Title: a conventional tag plus 3 to 4 words, e.g. "feat: add docker sandbox". -->

**Backlog item:** B-xx · Closes #<issue>
**Requirements:** <IDs from docs/requirements.md>

## Acceptance criteria

<!-- One row per criterion of the backlog item, copied word for word. -->

| Criterion | Evidence (test name, command output or screenshot) |
|---|---|
| | |

## How it works

<!-- 5 to 10 lines a reviewer can check against the code and later explain at the presentation. -->

## Not done or changed

<!-- Criteria left open, deviations from docs/implementation-plan.md section 4, follow-up issues. "None" if none. -->

## Checks

- [ ] `uv run ruff check .` and `uv run ruff format --check .`
- [ ] `uv run lint-imports`
- [ ] `uv run pytest` (and `uv run pytest -m docker` for sandbox or scoring work)
- [ ] The diff stays inside this item's files (implementation plan, section 6)
- [ ] No guard is weakened; nothing from `data/raw/` or `data/hidden/` is in code, tests, fixtures or docs
- [ ] The item's header line in `docs/backlog.md` is filled in

**Self-review findings not fixed, and why:**

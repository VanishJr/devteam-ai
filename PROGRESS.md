# Progress log

Dated entries, newest first, at least one per week. Past entries are never rewritten; a correction
goes into a new entry.

## Entry template

```markdown
## YYYY-MM-DD: short title

**Members:** who worked on what
**Completed:**
**Experiments and results:**
**Design changes:**
**Obstacles and fixes:**
**Links:** commits, issues, pull requests
**Next:**
```

---

## 2026-11-29: First commits and decisions on open points

**Members:** Ivan Logutov.

**Completed:**
- Made the first five commits: proposal, protocol with requirements and backlog, scaffolding,
  package skeleton, progress log.
- Replaced the list of questions for the instructor with our own decisions and their reasons
  (proposal, section 16).

**Experiments and results:** none yet.

**Design changes:**
- The points the course requirements leave open are now team decisions, not open questions. The
  main ones: what "matched budget" means, showing agents the function name and parameter names,
  the metric definitions, the provider, independent checks for a user's own task, MBPP+ as the
  additional tests, and recorded model sessions for the journey tests.
- v1.0 moved from 2027-01-10 to 2027-01-03. Presentations are expected in early January and the
  exact dates are not known, so everything a presentation needs is planned one week earlier. The
  week of January 4 is a buffer, and the extension-set sweep moved into it.
- Usability sessions moved to the week of December 28; participants are recruited in early
  December.
- If the pilot shows that many dev tasks fail only because the task text does not fix the output
  format, the team decides before the protocol is frozen whether to show one original assert as
  a public example. Before, this was a question for the instructor.

**Obstacles and fixes:**
- The previous entry planned to send questions to the instructor. We dropped that step: the
  course leaves these points to the team, and the proposal states every decision with its reason.

**Links:** commits `65dc303`, `f8ddb79`, `8ee1b50`, `f5d9bb5`, `ae748b4` (the first five). The
changes described here are in the commit that adds this entry.

**Next:**
- Team review of the proposal and confirmation of responsibilities.
- Create the GitHub repository, issues and milestones from the backlog.
- Recruit three usability participants.
- Start backlog items B-01 to B-07 (CI, settings, data fetch and split, sandbox, hidden-test
  harness).

## 2026-11-28: Requirements analysis and project setup

**Members:** Ivan Logutov.

**Completed:**
- Read the course requirements for topic 7 and the instructor's announcement, and turned them into
  a checklist with IDs (`docs/requirements.md`), including ambiguous points and our reading of
  each.
- Compared three architecture options and chose one (see design changes).
- Drafted the project proposal (`docs/proposal.md`) and the evaluation protocol
  (`docs/protocol.md`).
- Created the repository skeleton: package layout with stub modules and tooling configuration.
  Two import contracts are configured that will keep run-time code away from hidden tests and
  scores; they pass trivially for now, because the stubs import nothing.
- Wrote the backlog with acceptance criteria for v0.1 and outlines for v0.2 and v1.0
  (`docs/backlog.md`).
- Added shared instructions for AI assistants (`AGENTS.md`, `CLAUDE.md`).
- Had the draft documents reviewed in four independent passes (evaluation plan, requirement
  coverage, an instructor's view with a fact check, skeleton and tooling) and revised them.

**Experiments and results:** none yet.

**Design changes:** these are the initial decisions.
- Own orchestration core in Python (explicit state machine), SQLite append-only event log,
  FastAPI + HTMX dashboard, one process. Chosen over a framework-based stack (LangGraph +
  Streamlit) because history, budget accounting and the hidden-test boundary must be auditable,
  and over a React + Postgres stack because of the time available before the presentations.
- Docker for the sandbox. A plain subprocess has no portable way to block network access, and
  cloud sandboxes would break the reproducible local startup.
- Claude for official evaluation runs, Gemini as a second adapter.
- One model for every role and every variant in the benchmark: Claude Haiku 5.5, because the full
  protocol on a larger model does not fit the budget. A pilot measures how much room for
  improvement it leaves.
- 100 held-out tasks from MBPP's official test range, sampled from tasks that also have MBPP+
  tests and whose reference solution passes in our sandbox, frozen before any prompt exists.
- After the review: the comparison is made at equal actual spend as well as at an equal cap; the
  decision rule is written down before any held-out run; the leak audit separates real leaks from
  material the model reproduces from memory; scores live in a separate database.

**Obstacles and fixes:**
- Exact presentation dates are not announced yet. Milestones assume v1.0 by 2027-01-10; the
  question is on the list for the instructor.
- The review found that two safeguards would not have worked as first written: the leak audit
  would have fired on every run, and a resumed sweep could have reused the answer of one
  repetition for another. Both are redesigned in `docs/protocol.md`.
- Responsibilities are proposed in the proposal and still need to be confirmed by the team.

**Links:** commits `65dc303` (proposal), `f8ddb79` (protocol, requirements, backlog), `8ee1b50`
(README, assistant instructions, ignore rules), `f5d9bb5` (package skeleton and tooling). No
issues yet; they are created from the backlog next week.

**Next:**
- Team review of the proposal and confirmation of responsibilities.
- Send the open questions to the instructor.
- Create the GitHub repository, issues and milestones from the backlog.
- Start backlog items B-01 to B-07 (CI, settings, data fetch and split, sandbox, hidden-test
  harness).

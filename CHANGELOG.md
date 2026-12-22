# Change log

Each release lists what it adds, by area, with the backlog items and pull requests. The weekly
details are in [PROGRESS.md](PROGRESS.md); the items and their acceptance criteria are in
[docs/backlog.md](docs/backlog.md).

## v0.1: feasibility and baseline (unreleased)

v0.1 shows that the pieces of the experiment work on their own: benchmark data, an isolated
sandbox, hidden-test scoring, a budgeted LLM gateway, a run engine with an append-only history,
and a first dashboard page. The one-shot baseline on five dev tasks completes the release.

### Benchmark data

- `devteam data fetch` downloads MBPP and MBPP+ at pinned revisions into the gitignored
  `data/raw/` folder and checks their SHA-256 checksums (B-04, #65).
- `devteam data split` writes what agents may see (task text and function signature) to
  `data/public/`, and the tests and reference solutions, each record with a leak marker, to
  `data/hidden/`. It refuses to replace hidden records unless it is run with `--force` (B-05, #67).
- `devteam preflight` runs every reference solution against both hidden suites in the sandbox
  and lists the eligible and the excluded tasks with reason codes (B-08, #84). On the real data:
  378 pool tasks, 373 eligible, 5 excluded.
- `devteam data freeze` draws the held-out, dev and extension lists once and writes them, task
  IDs only, to `splits/` (B-09, #85).

### Sandbox and scoring

- A sandbox image and a Docker runner run generated code in a new container each time: no
  network, a read-only file system, and limits on time, memory, processes and output. The
  report says how the run ended (B-06, #66, #80, #81).
- The hidden-test harness scores a code revision on both hidden suites in the sandbox; the code
  cannot spoil the final line of the report (B-07, #80).

### LLM access

- Typed settings read from `.env`, with a test that keeps `.env.example` in step (B-03, #50).
- The LLM gateway with retries and a scripted LLM for tests, so no test calls a paid provider
  (B-12, #53).
- A Claude adapter; only `devteam.llm` may import a provider SDK (B-13, #56).
- A budget ledger that stops a run at its token cap (B-14, #62).
- A call log of every model call; a step that is repeated reuses its logged response instead of
  calling the model again (B-15, #58).

### Run engine and storage

- Domain types, events, the state machine and the variant configurations; the engine records
  every step as an event and checks that run-time code never reads scores (B-10, #52, #57, #61,
  #69).
- An append-only event log and an artifact store in SQLite (B-11, #51).
- `devteam run --task ID` runs the `single-oneshot` variant on one public task.

### Dashboard

- `devteam serve` starts the dashboard on http://127.0.0.1:8000. The home page lists runs and has
  a form that submits a task, checked by `TaskSpec`; the run page shows the code revision, its
  provenance (model, prompt version, tokens) and the result of loading it in the sandbox (B-20,
  #82).

### Repository and process

- CI runs lint, format, the import contracts and the tests, including the Docker tests, on every
  push and pull request (B-01, #47).
- MIT license, issues, labels, milestones and a CODEOWNERS file that asks for a second reviewer
  on the guarded paths (B-02, #49, #64).

### Still open before the tag

- B-16: prompt templates for the `single-oneshot` variant.
- B-17: the scorer command and the scores database (`devteam score`).
- B-18: the sweep runner with its cost guard (`devteam eval`), and the one command of the demo.
- B-19: the one-shot pilot on the dev set.
- B-21: the demo command in the README, tag `v0.1`, the GitHub release and the release entry in
  `PROGRESS.md`.

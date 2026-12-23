# Change log

Each release lists what it adds, by area, with the backlog items and pull requests. The weekly
details are in [PROGRESS.md](PROGRESS.md); the items and their acceptance criteria are in
[docs/backlog.md](docs/backlog.md).

## v0.1: feasibility and baseline (unreleased)

v0.1 shows that the pieces of the experiment work on their own: benchmark data, an isolated
sandbox, a hidden-test harness, a budgeted LLM gateway, a run engine with an append-only
history, and a first dashboard page. A one-shot pilot on the dev set runs most of them
together (B-19).

### Benchmark data

- `devteam data fetch` downloads MBPP and MBPP+ at pinned revisions into the gitignored
  `data/raw/` folder and checks their SHA-256 checksums (B-04, #65).
- `devteam data split` writes what agents may see (task text and function signature) to
  `data/public/`, and the tests and reference solutions, each record with a leak marker, to
  `data/hidden/` (B-05, #67). It refuses to replace hidden records unless it is run with
  `--force` (#73).
- `devteam preflight` runs every reference solution against both hidden suites in the sandbox
  and lists the eligible and the excluded tasks with reason codes (B-08, #84). On the real data:
  378 pool tasks, 373 eligible, 5 excluded.
- `devteam data freeze` draws the held-out, dev and extension lists once and writes them, task
  IDs only, to `splits/`. The lists of 100, 30 and 236 tasks are committed, and CI fails if one of
  them changes (B-09, #85, #93, #97).

### Sandbox and hidden-test harness

- A sandbox image and a Docker runner run generated code in a new container each time: no
  network, a read-only file system, and limits on time, memory, processes and output. The
  report says how the run ended (B-06, #66, #80, #81).
- The hidden-test harness runs a code revision against both hidden suites in the sandbox. The
  MBPP+ suite passes only if a random line printed after its last test is seen, so code that
  exits early with code 0 fails (B-07, #80).
- `devteam score` runs every saved revision of a closed sweep, or of one finished run, against both
  hidden suites. The results go to a separate, append-only database that holds test numbers and
  outcomes, never test text (B-17, #90).

### LLM access

- Typed settings read from `.env`, with a test that keeps `.env.example` in step (B-03, #50).
- The LLM gateway with retries and a scripted LLM for tests, so no test outside those marked
  `live` calls a paid provider. An import contract lets only `devteam.llm` import a provider
  SDK (B-12, #53).
- A Claude adapter behind the gateway (B-13, #56).
- A budget ledger that stops a run at its token cap (B-14, #62).
- A call log of every model call; a step that is repeated reuses its logged response instead of
  calling the model again (B-15, #58).

### Run engine and storage

- Domain types, events, the state machine and the variant configurations; the engine records
  every step as an event and checks that run-time code never reads scores (B-10, #52, #57, #61,
  #69).
- An append-only event log and an artifact store in SQLite (B-11, #51).
- A read model, `list_runs` and `get_run`, that shows each run from its events, its artifacts
  and the call log (#79, closes issue #55).
- `devteam run --task ID` runs `single-oneshot` on one dev task (B-16, #77; dev tasks only,
  #86).
- The first prompt templates, version `v1`: the code call and the repair call of
  `single-oneshot`, with the tuning log `src/devteam/agents/prompts/TUNING.md` (B-16, #99).
- Groundwork for the sweep runner: the engine can run a task inside a sweep and start a voided
  run again under a new start number, and `devteam.llm.pricing` holds the one price table
  (B-18 in part, #75, #91).
- `devteam eval` runs a sweep: the chosen variants over a task list for a number of
  repetitions. It writes a manifest before the first call, refuses a sweep whose cost bound
  (runs times token cap times output price) exceeds the USD cap, continues an open sweep with
  `--resume`, and closes the sweep with the head of its event log once every entry has a run
  that counts. `devteam report` prints pass rate, tokens and USD per variant of a scored sweep
  (B-18, #98).
- `devteam demo` runs the one-shot agent on the first five dev tasks, scores the code and prints
  the scores. It starts `eval`, `score` and `report` as separate processes, so the one that runs
  agents never loads scoring code. `devteam eval --limit N` takes only the first N tasks of the
  dev list; the official lists take no limit (B-21, #101).

### Dashboard

- `devteam serve` starts the dashboard on http://127.0.0.1:8000. The home page lists runs and has
  a form that submits a task, checked by `TaskSpec`; the run page shows the code revision, its
  provenance (model, prompt version, tokens) and the result of loading it in the sandbox. Both
  pages get their data from the read model of #79 (B-20, #82).

### One-shot pilot

- `single-oneshot` on the 30 dev tasks, three repetitions, with Claude Haiku 5.5 and Claude
  Sonnet 5.5 at a cap of 10,000 tokens per run: 71.1% and 83.3% of the runs pass both hidden
  suites, for USD 0.15 in all. By a first, unchecked labelling, 39 of the 41 failures are
  about a format the task text does not fix (B-19, #102). Details are in `PROGRESS.md`,
  2026-12-23.

### Repository and process

- CI runs lint, format, the import contracts and the tests, including the Docker tests, on every
  push and pull request (B-01, #47).
- MIT license, issues, labels, milestones and a CODEOWNERS file that asks for a second reviewer
  on the guarded paths (B-02, #49, #64).

### Still open before the tag

- B-21: tag `v0.1`, the GitHub release and the release entry in `PROGRESS.md`.
- The version is raised for the tag. It is still `0.0.0` in `pyproject.toml`, in
  `src/devteam/__init__.py` and in `uv.lock`, which `uv lock` brings up to date.

# Backlog

Work items for all three releases. Items for v0.1 are specified in full; items for v0.2 and v1.0
are outlines that get full acceptance criteria when the previous release is out.

- Each item is one GitHub issue with the same number: B-07 is issue #7. Step 0 of the
  [implementation plan](implementation-plan.md) is issue #42. When an item's text changes here,
  update its issue too.
- **Priority:** P0 is required for the release, P1 is wanted, P2 is dropped first.
- **Owner, Issue, PR, Closed** and **Done by** are filled in as the work happens. "Done by" says
  who actually did what, in one line.
- Requirement IDs refer to [requirements.md](requirements.md). "Team practice" marks work the
  course does not ask for.
- An item is done when its acceptance criteria are met, tests pass in CI and the change is
  reviewed by a second team member.
- Terms such as run, revision and sweep are defined in the glossary of
  [proposal.md](proposal.md); the evaluation rules are in [protocol.md](protocol.md).

## v0.1: feasibility and baseline (2026-12-22)

v0.1 proves that the risky parts work: data with a clean public/hidden split, the sandbox,
hidden-test scoring, budget-controlled LLM calls and the one-shot baseline.

### Order of work

| Step | Items | Why in this order |
|---|---|---|
| 1 | B-01, B-02, B-03 | CI and settings first, so every later change is checked |
| 2 | B-04, B-05 | Data and the public/hidden split |
| 3 | B-06, B-07 | The sandbox is the biggest technical risk; the hidden-test harness needs it |
| 4 | B-08, B-09 | Check every reference solution, then freeze the task lists. No prompt exists yet |
| 5 | B-10, B-11 | Types, events and storage that everything else writes to |
| 6 | B-12, B-13, B-14, B-15 | Gateway, Claude adapter, budget, call log |
| 7 | B-16, B-17, B-18 | One-shot baseline, scoring and a small sweep runner |
| 8 | B-19, B-20, B-21 | Pilot, first dashboard page, release |

### B-01 · CI pipeline · P0

**Owner:** Ivan · **Issue:** #1 · **PR:** #47 · **Closed:** – · **Done by:** Ivan (workflow, hash check for `splits/`)

**Why:** every push must run the tests and the hidden-data import contracts.

**Acceptance criteria**
- [ ] A GitHub Actions workflow runs `uv sync --locked`, `ruff check`, `ruff format --check`,
      `pytest` and `lint-imports` on every push and pull request.
- [ ] Tests marked `docker` run in CI; tests marked `live` never do.
- [ ] A failing check blocks merging into `main`.
- [ ] Once the task lists are frozen (B-09), CI compares the hashes of the files in `splits/` with
      the recorded ones.

**Requirements:** N8, R2

### B-02 · Repository housekeeping · P1

**Owner:** Wai Yan · **Issue:** #2 · **PR:** #49, #64 · **Closed:** 2026-12-14 · **Done by:** Wai Yan (CODEOWNERS), Ivan (license, issues, labels and milestones)

**Why:** the instructor expects visible, continuous development by all three members.

**Acceptance criteria**
- [ ] A license for the repository is chosen and added.
- [ ] Issues, labels and milestones v0.1, v0.2 and v1.0 exist on GitHub, created from this file,
      and every item here links its issue.
- [ ] `main` is protected: changes arrive by pull request with one review and are merged with
      "Rebase and merge" only. If the GitHub plan does not offer branch protection, the rule is
      kept by agreement and noted in `PROGRESS.md`.
- [ ] A CODEOWNERS file asks for a second reviewer on `src/devteam/scoring/`,
      `src/devteam/benchmark/`, `src/devteam/llm/budget.py`, `pyproject.toml`, `splits/` and
      `docs/protocol.md`.
- [ ] Each member has confirmed availability for the holiday weeks and both presentation weeks.

**Requirements:** R2, R7, R10; team practice (license, branch protection)

### B-03 · Typed settings · P0

**Owner:** Ivan · **Issue:** #3 · **PR:** #50 · **Closed:** 2026-12-05 · **Done by:** Ivan (settings, drift test for `.env.example`)

**Why:** one place for models, budgets, limits and paths. Almost every other item reads them.

**Acceptance criteria**
- [ ] Settings are read from the environment and `.env`, with types and defaults.
- [ ] A missing API key gives an error that names the variable.
- [ ] `.env.example` lists every variable; a test fails if the two drift apart.
- [ ] The settings object has no field for the hidden or raw data folders; a test asserts it.
- [ ] Relative paths are resolved from the repository root, not from the current directory.
- [ ] Benchmark mode rejects per-role models.

**Requirements:** N5, N6, N8

### B-04 · Download MBPP and MBPP+ · P0

**Owner:** Artur · **Issue:** #4 · **PR:** #65 · **Closed:** 2026-12-14 · **Done by:** Artur (fetch command), Ivan (review fixes)

**Why:** the benchmark data must be obtainable by anyone with one command and never stored in git.

**Acceptance criteria**
- [ ] `devteam data fetch` downloads MBPP-sanitized and MBPP+ at pinned revisions into the raw
      data folder.
- [ ] Checksums are verified; a mismatch stops the command with a clear error.
- [ ] Running the command twice does not download again.
- [ ] Without network access the command fails with a readable message, not a stack trace.
- [ ] `git status` shows no data files after the command.

**Requirements:** D1, D3

### B-05 · Public/hidden split, signatures and markers · P0

**Owner:** Artur · **Issue:** #5 · **PR:** #67 · **Closed:** 2026-12-14 · **Done by:** Artur (split, signatures, markers, self-check); Ivan (review fixes)

**Why:** agents may see the task text and the function signature, nothing else.

**Acceptance criteria**
- [ ] `devteam data split` writes public records (task id, task text, function name, parameter
      names) and hidden records (tests, reference solution) to separate folders.
- [ ] The function called by the tests is found in the MBPP+ reference solution with `ast`. Its
      name and parameter names, with default values, become the signature; type annotations and
      docstrings are dropped.
- [ ] Tasks whose signature cannot be extracted are listed with a reason and excluded from the
      pool; the count is reported.
- [ ] Every hidden record gets a unique random marker line for the leak audit.
- [ ] The command checks its own output and fails if a public record contains an assert, a test
      field, solution code or a marker.
- [ ] A unit test proves the same on made-up records, because the real data is not available in
      CI.
- [ ] `PublicTask` has no field that could hold tests or solutions.
- [ ] The split can also write public records without signatures, as a fallback (proposal section
      16, decision 2).
- [ ] The command never writes to `splits/`.

**Requirements:** N4, D1

### B-06 · Sandbox image and Docker runner · P0

**Owner:** Artur · **Issue:** #6 · **PR:** #66, #80, #81 · **Closed:** 2026-12-14 · **Done by:** Artur (sandbox image, in-container runner, Docker runner and its limit tests), Ivan (review fixes: savable report text, container removal on every path, message cut in the runner, duplicate test IDs; code loaded as a module, failed starts told apart from failed code, memory kills recognised without Docker's mark)

**Why:** generated code must be isolated and limited. This is the main technical risk.

**Acceptance criteria**
- [ ] A pinned image with a non-root user, Python 3.13 and a pinned numpy. The MBPP+ tests need
      numpy; it is the only third-party package.
- [ ] An in-container runner prints one JSON line per finished test: pass, fail or error, with
      captured output.
- [ ] Each execution uses a new container that is removed afterwards. It starts with no network, a
      read-only root filesystem, a 16 MB scratch area, a memory limit with swap disabled, CPU and
      process limits, all capabilities dropped and no new privileges.
- [ ] The host stops the container at the wall-clock limit. The test that was running is recorded
      as `timeout`, later tests as `not run`.
- [ ] Integration tests, marked `docker`, prove each limit with an observable result:
  - [ ] an infinite loop ends within the time limit plus 2 seconds and is reported as `timeout`;
  - [ ] allocating 1 GB ends the container with the reason "out of memory" while the test process
        on the host keeps running;
  - [ ] a network request from inside fails with a connection error;
  - [ ] writing outside the scratch area fails, and so does writing more than 16 MB into it;
  - [ ] starting 1,000 processes fails at the process limit and the execution still ends in time;
  - [ ] output beyond 1 MB is cut and flagged.
- [ ] After the test suite, `docker ps -a` shows no container left from it.
- [ ] A fake sandbox exists for unit tests.

**Requirements:** F5, N1, N2, E4

### B-07 · Hidden-test harness · P0

**Owner:** Artur · **Issue:** #7 · **PR:** #80 · **Closed:** – · **Done by:** Artur (harness, loading of hidden records), Ivan (review fixes: final line that the code cannot spoil, reloadable results, refusal of empty MBPP+ scripts, errors without unknown keys)

**Why:** scoring must give the right answer for a known-correct and a known-wrong solution before
anything depends on it.

**Acceptance criteria**
- [ ] Given a code text and a task id, the harness runs the original asserts one by one and the
      MBPP+ test script in the sandbox, under the scoring time limit.
- [ ] The MBPP+ script counts as passed only if a final line printed after the last test is seen.
      Exit code 0 alone is not enough.
- [ ] Results are kept per suite, and per test for the original asserts.
- [ ] The hidden data folder is resolved only inside `devteam.scoring.hidden_store`.
- [ ] Unit tests with made-up hidden records: a correct solution passes, a wrong one fails, a
      function that returns `None` fails, and code that exits early with code 0 fails.

**Requirements:** F8, N4, E1

### B-08 · Reference check for every pool task · P0

**Owner:** Artur · **Issue:** #8 · **PR:** #84 · **Closed:** – · **Done by:** Artur (reference check, pool listing, `devteam preflight`), Ivan (run on the real data, review fix: timeout reason code)

**Why:** a task whose own reference solution fails in our sandbox would be failed by every variant
or flip between runs. We must find such tasks before the lists are frozen, not after.

**Acceptance criteria**
- [ ] `devteam preflight` runs the MBPP+ reference solution of every pool task against both hidden
      suites three times.
- [ ] A task is eligible if all three runs pass and each takes at most one third of the scoring
      time limit.
- [ ] The output is a list of eligible IDs and a list of excluded IDs with reason codes. It
      contains no test text.
- [ ] As a check of the harness, a function that returns `None` fails every pool task.
- [ ] Pool size, eligible count and exclusion reasons are recorded in `PROGRESS.md`.

**Requirements:** D1, E1

### B-09 · Freeze the held-out, dev and extension lists · P0

**Owner:** Ivan · **Issue:** #9 · **PR:** #85 · **Closed:** – · **Done by:** Ivan (freeze command)

**Why:** the task lists must be fixed before any prompt is written, or the results are not
held-out.

**Acceptance criteria**
- [ ] `devteam data freeze` samples with a fixed seed: 100 held-out IDs from eligible tasks in
      MBPP's test range (IDs 11 to 510) and 30 dev IDs from eligible tasks in the train and
      validation ranges (IDs 511 to 974). All other eligible tasks except IDs 1 to 10 form the
      extension list.
- [ ] The three lists do not overlap.
- [ ] `splits/heldout_100.txt`, `splits/dev.txt` and `splits/extension.txt` are committed in one
      commit and contain IDs only.
- [ ] The command refuses to overwrite existing lists.
- [ ] Running the sampling again in a temporary folder produces identical files.
- [ ] The commit hash and the file hashes are recorded in `PROGRESS.md`.
- [ ] No prompt template exists in the repository at that commit.

**Requirements:** D1, E1

### B-10 · Domain types, events and the engine with variant configurations · P0

**Owner:** Ivan · **Issue:** #10 · **PR:** #52, #57, #61, #69 · **Closed:** 2026-12-14 · **Done by:** Ivan (state machine and variant configurations, handoff types and task view, event types, engine and scoring check)

**Why:** every later item builds on these types, and events cannot be changed once written.

**Acceptance criteria**
- [ ] The handoff types `TaskSpec`, `FunctionSignature`, `Plan`, `CodeRevision`, `TestSuite`,
      `ExecutionReport`, `ChangeRequest`, `TestDispute` and `AcceptanceDecision` validate their
      content.
- [ ] `TaskSpec` rejects an empty or oversized specification. The web form and the CLI share this
      validation.
- [ ] The view of a task that agents receive has no field for held-back acceptance checks.
- [ ] Every event carries the IDs of its project, task, attempt, parent attempt, run and, for a
      retry, the event it started from.
- [ ] The state table in proposal section 6 is implemented as an explicit state machine, with a
      test for every allowed transition and for the forbidden ones.
- [ ] The five variants are configurations of the engine. A test asserts that the four iterative
      ones differ only in the two switches: plan call, and tests written without sight of the
      code.
- [ ] Only `single-oneshot` has to run end to end in v0.1. The loop arrives with B-22.
- [ ] Every run checks at start that no scoring module is loaded in its process.
- [ ] A unit test imports the run-time packages in a fresh interpreter and asserts that no scoring
      module was loaded.

**Requirements:** F7, F9, F12, F13

### B-11 · Event log and artifact store · P0

**Owner:** Ivan · **Issue:** #11 · **PR:** #51 · **Closed:** 2026-12-05 · **Done by:** Ivan (schema and migration, event log, artifact store)

**Why:** an unchangeable record is a core requirement and everything else writes to it.

**Acceptance criteria**
- [ ] The SQLite schema is created by a migration step.
- [ ] Events are appended with the hash of the previous event; a verify function detects a
      modified row.
- [ ] A test proves that UPDATE and DELETE on events and artifacts are rejected by the database.
- [ ] Artifacts are stored by content hash; storing the same content twice creates one entry.
- [ ] An artifact produced by a model links to the LLM call that produced it.

**Requirements:** F9, N3, N6

### B-12 · LLM gateway and scripted LLM · P0

**Owner:** Ivan · **Issue:** #12 · **PR:** #53 · **Closed:** 2026-12-05 · **Done by:** Ivan (scripted LLM and session format, gateway with retries, provider SDK contract)

**Why:** every model call must go through one point that can count and log.

**Acceptance criteria**
- [ ] A provider-neutral client interface with request, response and token-usage types.
- [ ] A request is a list of parts, each tagged by origin: our template, a public task field,
      model output or sandbox output. The leak audit depends on these tags.
- [ ] A scripted LLM replays a hand-written or recorded session in order and reports usage.
- [ ] Unit tests cover the interface with the scripted LLM.
- [ ] No module outside `devteam.llm` imports a provider SDK; an import-linter contract checks it.

**Requirements:** N5, N6

### B-13 · Claude adapter · P0

**Owner:** Ivan · **Issue:** #13 · **PR:** #56 · **Closed:** 2026-12-10 · **Done by:** Ivan (Claude adapter, input-token count for the budget, call parameters for the call log)

**Why:** official runs use Claude.

**Acceptance criteria**
- [ ] The adapter sends a request through the official SDK and returns the output plus token
      usage, including thinking tokens and any cached-token fields.
- [ ] The effort level comes from the settings and is logged with the call.
- [ ] The model id returned by the provider is stored with the response.
- [ ] Output is requested against a schema. Validating it against the handoff type is the job of
      `devteam.agents`.
- [ ] The SDK's own retries are off. The gateway retries rate-limit and server errors with
      backoff, and every attempt is logged. Other errors are raised with a clear message.
- [ ] A refusal and a cut-off response are returned as their own outcomes, not as errors.
- [ ] Benchmark mode uses no prompt caching and no fallback model.
- [ ] An integration test marked `live` makes one real call. It never runs by default.

**Requirements:** N5, N6

### B-14 · Budget ledger · P0

**Owner:** Ivan · **Issue:** #14 · **PR:** #62 · **Closed:** 2026-12-14 · **Done by:** Ivan (budget rules and ledger, budget and ledger steps of the gateway, counting in the scripted LLM)

**Why:** equal budgets are the basis of the comparison.

**Acceptance criteria**
- [ ] A run has one cap on total tokens: input plus output, thinking included.
- [ ] Before a call, the gateway counts the input tokens and limits the response to what is left
      of the budget.
- [ ] If less than 2,000 tokens would remain for the response, the call is refused and the run
      ends as `budget_exhausted`.
- [ ] A response cut off by the limit is counted and ends the run the same way; the last complete
      revision is final.
- [ ] Usage is recorded per role and per kind of call.
- [ ] The running total is recorded whenever a revision is saved.
- [ ] The ledger of a resumed run is rebuilt from the call log and equals the original.
- [ ] Unit tests cover: under the cap, exactly at the 2,000-token floor, a refused call, a cut-off
      response, and several roles sharing one budget.
- [ ] The iteration limit is not part of the ledger; the orchestrator owns it.

**Requirements:** F12, N5, E2

### B-15 · LLM call log · P0

**Owner:** Ivan · **Issue:** #15 · **PR:** #58 · **Closed:** 2026-12-11 · **Done by:** Ivan (call log table, call log, reuse and logging in the gateway)

**Why:** provenance, resuming without paying twice, and input for the leak audit.

**Acceptance criteria**
- [ ] Every attempt of every request and response is stored through `devteam.storage` with model
      id, parameters, effort level, prompt version, usage, timestamp and the tagged request parts.
- [ ] A stored response is reused only for the same sweep, task, variant, repetition and step
      number.
- [ ] A unit test shows that two repetitions with identical prompts make two provider calls.
- [ ] A unit test shows that a restarted run reuses completed calls and repeats none.
- [ ] The leak audit can read the log.

**Requirements:** N3, N6

### B-16 · The `single-oneshot` variant · P0

**Owner:** unassigned · **Issue:** #16 · **PR:** – · **Closed:** – · **Done by:** –

**Why:** the floor every other variant is compared with, and the first end-to-end run.

**Acceptance criteria**
- [ ] `devteam run --variant single-oneshot --task <id>` produces one code revision for a public
      task.
- [ ] The run goes through the gateway, respects the budget and writes events and artifacts.
- [ ] The prompt template is written only after B-09, and its version id is stored with the call.
- [ ] A unit test runs the variant end to end with the scripted LLM and the fake sandbox.

**Requirements:** F3, F12, E2

### B-17 · Scorer command and scores database · P0

**Owner:** unassigned · **Issue:** #17 · **PR:** – · **Closed:** – · **Done by:** –

**Why:** success is decided by hidden tests, independently of the agents.

**Acceptance criteria**
- [ ] `devteam score` runs every saved revision of a closed sweep, or of one finished run, against
      both hidden suites with the harness from B-07.
- [ ] Results go to a separate database file that stores test numbers and outcomes only, never
      test text or assertion messages.
- [ ] The command refuses a sweep that is not closed.
- [ ] Run-time code never calls the scorer; `lint-imports` passes both contracts.
- [ ] Scoring the same sweep twice gives identical results; a test checks this on made-up data.

**Requirements:** F8, N4, N7, E1

### B-18 · Small sweep runner with cost guard · P0

**Owner:** unassigned · **Issue:** #18 · **PR:** – · **Closed:** – · **Done by:** –

**Why:** the pilot and the v0.1 evidence command need to run a variant over a task list.

**Acceptance criteria**
- [ ] `devteam eval` runs the chosen variants over a task list for a number of repetitions.
- [ ] Before the first call it writes a manifest of the official runs.
- [ ] It refuses to start if runs times token cap times output price exceeds the USD cap. Prices
      come from one table in `devteam.llm.pricing`.
- [ ] Runs execute at a fixed concurrency, with variants interleaved in a seeded order.
- [ ] A restarted sweep continues without repeating a completed call.
- [ ] When every run is final, the sweep is closed and the head hash of its event log is recorded.
- [ ] `devteam report` prints pass rate, tokens and USD per variant for a scored sweep.

**Requirements:** E1, E2, N5

### B-19 · One-shot pilot on the dev set · P0

**Owner:** unassigned · **Issue:** #19 · **PR:** – · **Closed:** – · **Done by:** –

**Why:** measure how much room for improvement the benchmark model leaves, and what a run costs.

**Acceptance criteria**
- [ ] A team member has approved the paid run.
- [ ] `single-oneshot` runs on the 30 dev tasks, three repetitions, with Claude Haiku 5.5 and
      Claude Sonnet 5.5, at the pinned effort level and a cap of 10,000 tokens per run.
- [ ] Pass rates per suite and combined, tokens and cost are recorded.
- [ ] Every failure is labelled "format not fixed by the task text" or "logic", and the share of
      each is reported.
- [ ] The pilot is written up in `PROGRESS.md`, including what it cost.
- [ ] If the first kind of failure exceeds 10% of the dev tasks, the team takes the decision
      described in protocol section 5 and records it in `PROGRESS.md`.
- [ ] The token cap and the iteration limit stay provisional until the dress rehearsal (B-31).

**Requirements:** E1, N5, N8

### B-20 · First dashboard page · P1

**Owner:** Wai Yan · **Issue:** #20 · **PR:** #82 · **Closed:** 2026-12-17 · **Done by:** Wai Yan (pages, form, `devteam serve`), Ivan (review fixes: real read model, guards of the form, form parsing, error pages)

**Why:** v0.1 should already be an application, and the dashboard must not be built in one week.

**Acceptance criteria**
- [ ] `devteam serve` starts the application; the home page lists runs.
- [ ] A form submits a task, validated by `TaskSpec`, and starts a `single-oneshot` run.
- [ ] The run page shows the code revision, its provenance (model, prompt version, tokens) and
      the result of loading it in the sandbox.
- [ ] A test drives the pages with the scripted LLM and the fake sandbox.

**Requirements:** F1, F14, F15

### B-21 · Release v0.1 · P0

**Owner:** Wai Yan · **Issue:** #21 · **PR:** #92 · **Closed:** – · **Done by:** Wai Yan (change log, README)

**Why:** a tagged, reproducible milestone is required.

**Acceptance criteria**
- [ ] The README explains setup and one command that runs the one-shot baseline on five dev tasks
      and prints scores.
- [ ] A change log for v0.1 exists.
- [ ] Tag `v0.1` is pushed and a GitHub release is published.
- [ ] `PROGRESS.md` has an entry for the release with links.

**Requirements:** R4, R6

## v0.2: integrated workflow (2026-12-27)

Outlines. Each item gets full acceptance criteria when v0.1 is released.

| ID | Item | Priority | Requirements | Done when |
|---|---|---|---|---|
| B-22 | Loop engine and the four iterative variants from shared templates | P0 | F2 to F7, F12, E2, E3 | All four run end to end with the scripted LLM; a test shows they use the same templates and call sequence |
| B-23 | Prompt templates, developed on the dev set, with a tuning log | P0 | N6 | Every variant had the same number of tuning rounds; the log is committed |
| B-24 | Dispute step for wrong tests | P1 | F6 | A disputed test is derived again without the code; the step is kept only if it passes the dev-set rule in protocol section 5 |
| B-25 | Resume, replay and retry | P0 | F13, F15 | An interrupted run is found at startup and resumed without a repeated call; a stored execution replays with the same result; a retry starts a linked attempt from the checkpoint after the plan or after the tests |
| B-26 | Projects and attempt tracking | P0 | F13 | Tasks are saved in projects and survive a restart; every attempt and open issue of a task is listed |
| B-27 | Dashboard: intake, run timeline, plan, revisions and diffs, tests and results | P0 | F1, F14 | Journey J2 can be followed by hand up to the diff |
| B-28 | Dashboard: review and approval, held-back acceptance checks, export bundle | P0 | F8, F10, F11 | Export is impossible before approval; without held-back checks the page says "passed agent tests only" |
| B-29 | Leak audit | P0 | N4 | A planted marker and a planted hidden line in a template part are reported; a memorised line in model output is counted but not reported as a leak |
| B-30 | Gemini adapter | P2 | Team practice | `DEVTEAM_PROVIDER=gemini` runs one task; a rate limit gives a readable message |
| B-31 | Dress rehearsal on the dev set and protocol freeze | P0 | E1, E2, E3 | All five variants ran on the dev set through scoring, audit and analysis; cap and limits are set by the written rules; `docs/protocol.md` is tagged `protocol-v1` |
| B-32 | Journey fixtures and journey tests J1 to J5 | P0 | E4, E5 | Five journey tests pass in CI on recorded sessions |
| B-33 | Release v0.2 | P0 | R4, R6 | Tag, change log, `PROGRESS.md` entry, README updated |

## v1.0: tested product and evidence (2027-01-03)

Outlines. Each item gets full acceptance criteria when v0.2 is released.

| ID | Item | Priority | Requirements | Done when |
|---|---|---|---|---|
| B-34 | Official sweep on the held-out set | P0 | E1, E2, E3 | 1,500 runs from the manifest are final and the sweep is closed, within the USD cap |
| B-35 | Scoring, leak audit and analysis of the official sweep | P0 | E1, E6, N7 | Two scoring passes agree; the audit reports no leak; the decision rule gives its verdict |
| B-36 | Extension-set sweep | P1 | E1 | Run under the same frozen protocol, in the buffer week after v1.0, if the rule in protocol section 11 allows |
| B-37 | Evaluation report | P0 | E6, R8 | Every failed task is listed by cause; cost and trade-offs are reported; the report can be regenerated from stored data |
| B-38 | Usability review | P0 | E7 | Three people outside the team each completed two tasks; difficulties are logged in `docs/usability/`; one improvement is shipped or a decision not to change is justified |
| B-39 | Experiment results in the dashboard | P1 | F14 | The dashboard shows the generated report for a scored sweep |
| B-40 | Final README, diagram, limitations, roadmap and demo script | P0 | R4, R8 | A new reader can install, run the tests and follow the demo |
| B-41 | Release v1.0 and presentation rehearsal | P0 | R6, E8 | Tag, change log, `PROGRESS.md` entry; each member has explained every part once |

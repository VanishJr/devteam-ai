# Backlog

Work items for all three releases. Items for v0.1 are specified in full; items for v0.2 and v1.0
are outlines that get full acceptance criteria when the previous release is out. B-22 has them
already, because its work started before v0.1 was released.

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

## v0.1: feasibility and baseline (2026-12-23)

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

**Owner:** Ivan · **Issue:** #1 · **PR:** #47, #93, #97 · **Closed:** 2026-12-23 · **Done by:** Ivan (workflow, hash check for `splits/`)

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

**Owner:** Artur · **Issue:** #6 · **PR:** #66, #80, #81, #96 · **Closed:** 2026-12-14 · **Done by:** Artur (sandbox image, in-container runner, Docker runner and its limit tests), Ivan (review fixes: savable report text, container removal on every path, message cut in the runner, duplicate test IDs; code loaded as a module, failed starts told apart from failed code, memory kills recognised without Docker's mark; containers started by image ID, image builds without provenance)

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

**Owner:** Artur · **Issue:** #7 · **PR:** #80 · **Closed:** 2026-12-17 · **Done by:** Artur (harness, loading of hidden records), Ivan (review fixes: final line that the code cannot spoil, reloadable results, refusal of empty MBPP+ scripts, errors without unknown keys)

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

**Owner:** Artur · **Issue:** #8 · **PR:** #84 · **Closed:** 2026-12-21 · **Done by:** Artur (reference check, pool listing, `devteam preflight`), Ivan (run on the real data, review fix: timeout reason code)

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

**Owner:** Ivan · **Issue:** #9 · **PR:** #85, #93, #97 · **Closed:** 2026-12-23 · **Done by:** Ivan (freeze command, draw, tests that hold the lists)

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

**Owner:** Ivan · **Issue:** #16 · **PR:** #77, #86, #99 · **Closed:** 2026-12-23 · **Done by:** Ivan (engine from the settings, `devteam run`, single agent and template loader; dev tasks only; prompt templates `v1`, tuning log and their test; the evidence run on dev task 554)

**Why:** the floor every other variant is compared with, and the first end-to-end run.

**Acceptance criteria**
- [ ] `devteam run --variant single-oneshot --task <id>` produces one code revision for a public
      task.
- [ ] The run goes through the gateway, respects the budget and writes events and artifacts.
- [ ] The prompt template is written only after B-09, and its version id is stored with the call.
- [ ] A unit test runs the variant end to end with the scripted LLM and the fake sandbox.

**Requirements:** F3, F12, E2

### B-17 · Scorer command and scores database · P0

**Owner:** Artur · **Issue:** #17 · **PR:** #90 · **Closed:** 2026-12-23 · **Done by:** Artur (scorer, scores database, record of a closed sweep, `devteam score`), Ivan (review fixes: every sandbox limit and a hash of the hidden records in the pass conditions, run start number, sweep files read once, runs of the manifest only, refusals instead of tracebacks, exit code 3, tests for the checks that had none)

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

**Owner:** Artur · **Issue:** #18 · **PR:** #75, #91, #98 · **Closed:** 2026-12-23 · **Done by:** Artur (sweep runner, sweep files, `devteam eval`; pass rate, tokens and USD per variant, `devteam report`), Ivan (engine entry point, price table, start number; review fixes: stopping under the lock, cost guard and prompt version on resume, Ctrl-C kept from Docker)

**Why:** the pilot and the v0.1 evidence command need to run a variant over a task list.

**Acceptance criteria**
- [ ] `devteam eval` runs the chosen variants over a task list for a number of repetitions.
- [ ] Before the first call it writes a manifest of the official runs.
- [ ] It refuses to start if runs times token cap times output price exceeds the USD cap. Prices
      come from one table in `devteam.llm.pricing`.
- [ ] Runs execute at a fixed concurrency, with variants interleaved in a seeded order.
- [ ] A restarted sweep continues without repeating a completed call.
- [ ] After an infrastructure failure an entry of the manifest is started again once, with start
      number 2 (protocol, section 10). If an infrastructure failure hits the new run too, it is
      not voided: it is resumed with start number 2 and no extra budget, as often as needed, until
      it has a final event. No entry gets start number 3.
- [ ] The runner gives an entry a new start number only when no run of the entry has a final
      event (protocol, section 10).
- [ ] When every entry of the manifest has a run that counts (protocol, section 10), the sweep is
      closed and the head hash of its event log is recorded.
- [ ] The sweep is not closed while an entry of the manifest has no run that counts: it has no
      run yet, or no run with its highest start number has a final event. The command then names
      the entries that block closing.
- [ ] `devteam report` prints pass rate, tokens and USD per variant for a scored sweep.

**Requirements:** E1, E2, N5

### B-19 · One-shot pilot on the dev set · P0

**Owner:** Ivan · **Issue:** #19 · **PR:** #102 · **Closed:** 2026-12-23 · **Done by:** Ivan (the two pilot sweeps, their scoring and the write-up in `PROGRESS.md`), the team (decision on public examples)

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

**Owner:** Ivan · **Issue:** #21 · **PR:** #92, #101, #103 · **Closed:** 2026-12-23 · **Done by:** Wai Yan (change log, README), Ivan (`devteam demo`, `devteam eval --limit`, version, tag and release)

**Why:** a tagged, reproducible milestone is required.

**Acceptance criteria**
- [ ] The README explains setup and one command that runs the one-shot baseline on five dev tasks
      and prints scores.
- [ ] A change log for v0.1 exists.
- [ ] Tag `v0.1` is pushed and a GitHub release is published.
- [ ] `PROGRESS.md` has an entry for the release with links.

**Requirements:** R4, R6

## v0.2: integrated workflow (2026-12-27)

Outlines. Each item gets full acceptance criteria when v0.1 is released. B-22 is specified in
full below the table.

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

### B-22 · Loop engine and the four iterative variants from shared templates · P0

**Owner:** Ivan · **Issue:** #22 · **PR:** – · **Closed:** – · **Done by:** –

**Why:** the loop is the system under test. The comparison of the variants is fair only if the
four iterative ones are one engine and one set of templates, and differ in the two switches alone.

**Acceptance criteria**
- [ ] `single-iter`, `team-notester`, `team-noplanner` and `team` run end to end with the scripted
      LLM and the fake sandbox, through `start_run`, `run_public_task` and `run_in_sweep`. The
      three signatures do not change.
- [ ] A run makes the calls of protocol section 3 in order: `plan` only with a plan call, `code`,
      `tests` once per run, an execution in the sandbox, then `change request` and `revise` after
      every execution that did not pass, until the iteration limit is reached. An execution did
      not pass if the code did not load, the execution did not complete or a test did not pass.
- [ ] A test runs the four variants on one task with the same scripted answers. Apart from the
      plan call the sequence of call kinds is identical, and every call of a kind uses the same
      template text, prompt version and output schema in all four.
- [ ] A run of an iterative variant depends on its configuration through `plan_call` and
      `blind_tests` alone; the name is only stored. A test gives one variant the switches of
      another and gets the other's requests, byte for byte.
- [ ] The role named in a request (`planner`, `coder`, `tester`, `single`) follows from the two
      switches. It is logged and is not part of what the provider receives; a test shows both.
- [ ] Every call gets its input as a type of its own, with no field for anything the table "What
      each call can see" does not list for it. The tester refuses every input type but its own
      two, and those have no field, at any depth, for the code, the plan steps or the text of a
      load error.
- [ ] One test per call and column of that table (plan, code, tests, change request, revise;
      blind tester, code in view), on a run with three revisions in which every plan step,
      acceptance criterion, revision, test, test result and change request holds a word of its
      own: the request holds exactly the words that the table and the readings below give its
      call, of what existed when the call was made. One revision does not load, and its report
      quotes it, as the sandbox writes it; that word reaches the code author and not the blind
      tester.
- [ ] The plan call sees the task only. A repair call sees the task, the answer that failed and
      the error types, and nothing else. It directly follows the call it repairs, is made by the
      same role and has the output schema of that call.
- [ ] Every call is one prompt built from one template. Each part that is not template text is
      built from a task field, a stored artifact, the payload of an earlier event of the run or,
      in a repair call, the failed answer in the call log, and from nothing else. It carries its
      origin: `model_output` for plan, code, tests, change requests and the two values of a
      repair call, `sandbox_output` for reports. A test builds every part again from the stored
      data.
- [ ] No input type has a field for the token cap, the tokens used or left, the iteration limit or
      the revisions left. A run with an unusual cap and limit has neither number in any request.
- [ ] The iteration limit comes from the settings (`DEVTEAM_ITERATION_LIMIT`). A run writes at
      most that many revisions; when the last one does not pass, the run ends as `failed` with
      reason `iteration_limit` and makes no further model call. The limit is stored in the
      call-log parameters of every call of an iterative variant, next to `token_cap`;
      `single-oneshot` does not get it.
- [ ] The token cap is enforced by the gateway alone. A call that the gateway refuses, or whose
      answer is cut off at the cap, ends the run at any step as `budget_exhausted` with the last
      complete revision as final, or none. No role gets such an answer, so its text never becomes
      a plan, a revision, a test suite or a change request.
- [ ] An answer that fails validation gets one repair call, counted against the budget; if the
      answer to the repair call fails too, the run ends as `failed` with reason
      `malformed_output`. A refusal of the model gets no repair call and ends the run the same
      way. Tests cover every kind of call.
- [ ] Generated code and tests reach only `Sandbox.execute`: the latest revision, the stored suite
      and the limits of the settings. A provider or sandbox error writes no event and leaves the
      run interrupted (`RunInterruptedError`).
- [ ] The loop writes the event types of B-10 and changes none; stored events stay valid. Every
      step checks its transition before it writes. Each plan, revision, suite and change request
      names the LLM call that wrote it, and `revision_created` carries the ledger total.
- [ ] The read model shows a run of an iterative variant as `ready_for_review`, `failed` or
      `budget_exhausted` at its end, and as `interrupted` after every other event the loop writes.
- [ ] `single-oneshot` is unchanged. A test committed before any source change of this item pins
      its requests, response limits, call-log parameters, events and IDs: for the code call, the
      repair call, every end of a run and a sweep run started again with its key. It passes with
      its pinned values unchanged at every commit of this item; each pull request says that this
      was checked on every one of its commits.
- [ ] The templates load when the prompts folder holds only `VERSION`, `code.txt` and
      `repair.txt`: `single-oneshot` runs, and an iterative variant is refused before anything is
      written, with a `NotImplementedError` that names the missing templates; `devteam run` prints
      it and exits with code 1. With all six templates, `devteam run` runs an iterative variant.
      Some of the loop's four templates without the others are a `TemplateError` for every
      variant.
- [ ] Inside a sweep, an iterative variant is refused with `RunAlreadyStartedError` (a
      `ValueError`) before anything is written if its run key already has a call with a
      response: such a run continues through resume (B-25), never by starting its key again.
      `single-oneshot` starts again as before.
- [ ] Where protocol section 3 leaves room, our reading is written into the protocol before this
      item closes:
  - [ ] "Task" includes the signature and the visible examples in every cell. The plan call,
        which the table does not list, sees the task only.
  - [ ] A change request follows every execution that did not pass, a load error included. None
        is written at the iteration limit.
  - [ ] `revise` sees the latest revision, every change request and every execution report. The
        blind change request sees the latest report only.
  - [ ] A report enters a prompt without durations and image, with at most the first 2,000
        characters of a load error and of the `stdout` of each test; an output cut this way is
        marked as cut.
  - [ ] The text of a load error can quote the code. The blind tester does not get it, only
        whether the code loaded.
  - [ ] A report quotes the line of a test that failed, so the code author sees that line in
        every variant.

Not part of this item: the dispute step (B-24); resume, replay and retry (B-25); the wording of
the templates (B-23); a human's change request and held-back checks (B-28).

**Requirements:** F2 to F7, F12, E2, E3

## v1.0: tested product and evidence (2027-01-03)

Outlines. Each item gets full acceptance criteria when v0.2 is released.

| ID | Item | Priority | Requirements | Done when |
|---|---|---|---|---|
| B-34 | Official sweep on the held-out set | P0 | E1, E2, E3 | Each of the 1,500 entries of the manifest has a run that counts and the sweep is closed, within the USD cap |
| B-35 | Scoring, leak audit and analysis of the official sweep | P0 | E1, E6, N7 | Two scoring passes agree; the audit reports no leak; the decision rule gives its verdict |
| B-36 | Extension-set sweep | P1 | E1 | Run under the same frozen protocol, in the buffer week after v1.0, if the rule in protocol section 11 allows |
| B-37 | Evaluation report | P0 | E6, R8 | Every failed task is listed by cause; cost and trade-offs are reported; the report can be regenerated from stored data |
| B-38 | Usability review | P0 | E7 | Three people outside the team each completed two tasks; difficulties are logged in `docs/usability/`; one improvement is shipped or a decision not to change is justified |
| B-39 | Experiment results in the dashboard | P1 | F14 | The dashboard shows the generated report for a scored sweep |
| B-40 | Final README, diagram, limitations, roadmap and demo script | P0 | R4, R8 | A new reader can install, run the tests and follow the demo |
| B-41 | Release v1.0 and presentation rehearsal | P0 | R6, E8 | Tag, change log, `PROGRESS.md` entry; each member has explained every part once |

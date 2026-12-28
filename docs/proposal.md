# DevTeam AI: Planner, Coder and Tester

**Project proposal, version 1.0 (2026-11-28)**

| | |
|---|---|
| Course | Deep Learning / Generative AI (DSC120C), University of Europe for Applied Sciences |
| Group | GenAI_DSC120C_04: Wai Yan Tun, Ivan Logutov, Artur Yurchenko |
| Topic | 7. DevTeam AI: Planner, Coder and Tester |

Where the course requirements leave room, we decided ourselves. These decisions and their reasons
are collected in section 16.

- The requirement checklist with IDs (F, N, D, E, R) is in [requirements.md](requirements.md).
- The evaluation protocol is in [protocol.md](protocol.md). Section 10 summarises it.
- Terms such as run, revision and sweep are explained in the glossary (section 17).

## 1. Problem statement

LLM coding assistants produce code that looks right. Whether it is right is a separate question,
and the assistant usually leaves it to the user. Multi-agent setups add a second problem: several
agents agreeing with each other looks like verification, but nobody has run anything.

DevTeam AI addresses both.

- **As a product**, it takes a short specification of a Python function and returns code only
  together with evidence: tests that were executed in a sandbox, the full revision history, and a
  human approval step before export.
- **As an experiment**, it tests whether splitting the work between a planner, a coder and a
  tester improves verified correctness compared with a single agent that gets the same token
  budget, or whether it only costs more.

**In scope:** single Python functions that can be specified in a few sentences.
**Out of scope:** multi-file projects, other languages, a hosted multi-user service, model
fine-tuning.

## 2. Intended users

| User | Need | What the product gives them |
|---|---|---|
| A developer or student who needs a small, well-defined function (primary) | Code they can trust without re-deriving it | Executed tests, a test report, diffs between revisions, an approval gate, an export bundle |
| A reviewer who must sign off on generated code | A record of what was generated, by which model and prompt, and why it was accepted | A history that cannot be edited unnoticed, provenance, replay of any failure |
| An evaluator: the team and the instructor | A fair comparison of agent designs | Benchmark mode with one engine, one budget, hidden tests, and a cost and failure report |

**Example.** A student needs a function that converts strings such as `"1h30m"` into seconds. They
type the requirement into the dashboard and add two checks of their own that the agents will not
see. They watch the first version fail a test, read the tester's change request, and see the
second version pass. They compare the two versions, approve, and download the code with its tests
and the test report.

The application runs locally for one user. There are no accounts; the approver types a name, which
is stored with the decision.

## 3. Functional requirements

| Area | What the system does | IDs | Verified by |
|---|---|---|---|
| Intake | Accepts a task description with an optional signature, visible examples (shown to agents) and held-back acceptance checks (never shown to agents). Rejects an empty or oversized specification with a clear message | F1 | J1 |
| Planning | The planner produces steps and acceptance criteria as a structured plan | F2 | Unit tests, J1 |
| Implementation | The coder produces a Python implementation and revises it | F3, F6 | Unit tests, J2 |
| Independent tests | The tester writes normal and adversarial tests from the task and the plan's acceptance criteria, without seeing the implementation | F4 | Unit test on what the tester prompt contains |
| Execution | Code and tests run in a sandbox; every test ends as pass, fail, error, timeout or not run | F5 | Integration tests, J3 |
| Feedback loop | The tester turns failures into a change request for the coder. The loop is bounded by an iteration limit and a token cap | F6, F7 | Unit tests, J2 |
| Acceptance | A result is accepted only when independent checks pass. On benchmark tasks, hidden tests decide. On a user's task, the user's held-back checks decide (section 7) | F8 | Scorer tests, J1 |
| History | Every revision, test result, change request and acceptance reason is stored in an append-only log. A later edit would be detected | F9 | Storage tests, J2 |
| Review and export | A human sees diffs and a reproducible test report, approves, and exports code, tests and report | F10, F11 | J1, J2 |
| Baselines | One-shot and iterative single agents and two ablations run on the same engine with the same budget | F12 | Unit tests on the variant configurations |
| Projects and attempts | Tasks are saved in projects. Each attempt is tracked; a failure can be replayed and a task retried from a checkpoint | F13 | J1, J5 |
| Inspection | The dashboard shows the plan, the code versions, the tests, the change requests and the full test outcome | F14 | J1, J2 |
| Product quality | Integrated application with validation, recoverable failures and retained state | F15 | J4 |

## 4. Non-functional requirements

Numbers marked provisional are calibrated on the dev set and frozen before any held-out run
([protocol.md](protocol.md), section 5). The freeze is recorded in `PROGRESS.md`.

| Area | Target | IDs |
|---|---|---|
| Isolation | Every execution runs in a fresh Docker container that is removed afterwards: no network, read-only root filesystem, non-root user, all Linux capabilities dropped, no host mounts except a read-only input | N1 |
| Limits (provisional) | Per execution, which is one run of a test suite against one revision: 10 s wall-clock, 256 MB memory with no swap, 1 CPU, 64 processes, 16 MB scratch space, 1 MB captured output. The host stops the container when the time is up | N2 |
| Budgets (provisional) | 30,000 total tokens and 10 revisions per run, identical for every variant; a USD cap per sweep | N5 |
| Hidden data | Kept away from run-time code by separate folders, import contracts checked in CI, scoring as a separate command, and a leak audit after every sweep | N4 |
| Traceability | Every LLM call is stored with model id, parameters, prompt version and token usage. Every artifact is stored under the hash of its content | N3, N6 |
| Success measure | Hidden-test correctness and regressions only. Output length and number of messages are never rewarded | N7 |
| Startup | Clone, `uv sync`, build the sandbox image, start. Documented in the README, with `.env.example` | N8 |
| Tests | Unit tests of core components with a scripted LLM and a fake sandbox, integration tests with real Docker, five journey tests | N8 |
| Recoverability | An interrupted run resumes from its last completed step without repeating paid calls | F15 |
| Compute | A laptop CPU and Docker. No GPU, no training | N9 |

## 5. Dataset access and license review

Checked on 2026-11-28.

| | MBPP | MBPP+ |
|---|---|---|
| What it is | Crowd-sourced entry-level Python problems, each with a description, a reference solution and assert-based tests: three in the original set, 3 to 7 in the sanitized subset | 378 of the MBPP-sanitized tasks with many more tests per task (EvalPlus states 35 times more), broken tasks removed and many reference solutions rewritten |
| Source | [google-research/mbpp](https://github.com/google-research/google-research/tree/master/mbpp) (`mbpp.jsonl`, `sanitized-mbpp.json`), mirrored at [Hugging Face](https://huggingface.co/datasets/google-research-datasets/mbpp) | [evalplus/mbppplus](https://huggingface.co/datasets/evalplus/mbppplus), project [evalplus](https://github.com/evalplus/evalplus) |
| License | CC-BY-4.0 according to the dataset card. The hosting repository is Apache-2.0 | Apache-2.0 |
| Size | 974 tasks in total, 427 in the hand-verified sanitized subset | 378 tasks |
| Access | Public download, no registration | Public download, no registration |
| Reference | Austin et al., "Program Synthesis with Large Language Models", arXiv:2108.07732, 2021 | Liu et al., "Is Your Code Generated by ChatGPT Really Correct? Rigorous Evaluation of Large Language Models for Code Generation", NeurIPS 2023. The paper introduces HumanEval+; MBPP+ was added to the EvalPlus project later |

**What the licenses require of us.** Both allow use and redistribution with attribution. We credit
both datasets in the README and in the final report. We still do not commit any copy: a script
will download the files at pinned revisions into a gitignored `data/` folder and verify their
checksums (backlog B-04). Only lists of task IDs are committed. This also keeps hidden tests out
of the repository.

**How we use the data.**

- **Pool:** the 378 MBPP+ tasks. All of them are also in MBPP-sanitized, whose descriptions and
  tests were corrected by a second round of annotators.
- **MBPP's own split.** MBPP assigns task IDs 11 to 510 to testing, 511 to 600 to validation, 601
  to 974 to training and 1 to 10 to few-shot examples. Of the 378 pool tasks, 224 are in the test
  range, 147 in the train and validation ranges and 7 are few-shot examples.
- **Eligibility.** Before sampling, we run the reference solution of every pool task against both
  hidden suites in our own sandbox. A task whose reference fails, or runs close to the time limit,
  is excluded. A task is also excluded if a function that only returns `None` passes one of its
  suites, because that suite cannot tell right from wrong code. This avoids excluding tasks after
  results are known.
- **Held-out set:** 100 eligible tasks sampled once with a fixed seed from the test range.
- **Dev set:** 30 eligible tasks from the train and validation ranges, used for prompt
  development, the pilot and the dress rehearsal.
- **Extension set:** all other eligible tasks, at most 241, for a secondary analysis (section 10).
- The three ID lists are committed together before any prompt is written. The few-shot IDs are not
  used.
- **Hidden tests:** the original asserts of each task and its MBPP+ tests. We count the MBPP+
  tests as the "additional generated or fault-oriented tests" the requirements ask for (decision
  6 in section 16).
- **Function signatures.** Only 14 of the 378 task texts name the function that the tests call.
  We copy the function name and the parameter names from the `def` line of the MBPP+ reference
  solution and give agents only that (decision 2 in section 16). As a fallback, the split can
  also produce task records without signatures; the scorer would then bind the candidate's single
  top-level function to the expected name.

**Known limitations of the data.**

- MBPP has been public since 2021 and is very likely in the training data of current models, so
  absolute pass rates are inflated. We compare variants on the same model and report how often
  the model reproduces hidden material from memory (section 10).
- Published MBPP results show the asserts in the prompt. Our agents see the task text and the
  signature only, so our numbers are not comparable with published ones.

## 6. Architecture

One Python process serves the dashboard and runs the orchestrator. Generated code runs only in
Docker containers. Hidden data and scoring sit outside the run-time side and are used by separate
commands.

```mermaid
flowchart TB
    user(["User"])
    cli(["CLI: run, eval"])

    subgraph app ["Run-time side"]
        web["Dashboard<br/>FastAPI + HTMX"]
        orch["Orchestrator<br/>state machine"]
        subgraph roles ["Agents"]
            planner["Planner"]
            coder["Coder"]
            tester["Tester"]
        end
        gateway["LLM gateway<br/>budget ledger"]
        store[("SQLite<br/>event log, artifacts,<br/>LLM call log")]
    end

    sandbox["Docker sandbox<br/>no network, CPU / memory / time limits"]
    providers[("Claude API / Gemini API")]

    subgraph bench ["Benchmark data: local, gitignored"]
        raw["MBPP and MBPP+ raw files"]
        split["Split"]
        public[("public:<br/>task text + signature")]
        hidden[("hidden:<br/>tests + reference solutions")]
    end

    subgraph indep ["Scoring side: separate commands, after a sweep is closed"]
        scorer["Scorer"]
        audit["Leak audit"]
        scores[("Scores database")]
        report["Metrics and report"]
    end

    user --> web
    cli --> orch
    web --> orch
    web --> store
    orch --> planner
    orch --> coder
    orch --> tester
    planner --> gateway
    coder --> gateway
    tester --> gateway
    gateway --> providers
    gateway --> store
    orch --> sandbox
    orch --> store

    raw --> split
    split --> public
    split --> hidden
    public --> orch

    store --> scorer
    hidden --> scorer
    scorer --> sandbox
    scorer --> scores
    store --> audit
    hidden --> audit
    scores --> report
    store --> report
```

### Components

| Component | Responsibility | Package |
|---|---|---|
| Dashboard | Task intake, run timeline, revisions and diffs, tests, review and approval, export, replay and retry | `web/` |
| Orchestrator | Explicit state machine; decides the next step, emits one event per step, enforces the iteration limit | `orchestrator/` |
| Agents | Build the prompt for a role from shared templates and validate its structured output | `agents/` |
| LLM gateway | The only place that calls a provider. Enforces the token cap, records every call | `llm/` |
| Sandbox | Runs code and tests in a disposable container and returns a result per test | `sandbox/` |
| Storage | Append-only event log, content-addressed artifacts, LLM call log | `storage/` |
| Benchmark data | Download, public/hidden split, frozen task lists, public task access | `benchmark/` |
| Scoring | Hidden tests, reference check, scorer, scores database, leak audit | `scoring/` |
| Evaluation | Sweeps over tasks and variants (run-time side); metrics and report (scoring side) | `evaluation/` |
| Export | Builds the bundle of code, tests, report and provenance | `export.py` |

### Three properties the design must enforce

1. **Hidden tests stay away from agents.** No single mechanism makes this certain, so we stack
   several and audit the result.
   - Data is split at download time into a public folder and a hidden folder. Run-time code has
     no setting for the hidden folder.
   - Run-time packages may not import the scoring package or read scores. A linter checks this in
     CI, and every run checks at start that no scoring module is loaded in its process.
   - Scoring is a separate command that runs after a sweep is closed, and writes to its own
     database.
   - A leak audit searches every logged prompt. It tells a real leak (hidden text in a part of the
     prompt that our code wrote) from memorisation (the model reproducing MBPP on its own).
2. **Every variant gets the same budget per run.** All LLM calls pass through one gateway with one
   ledger. Baselines and ablations are configurations of the same engine with the same prompt
   templates, so accounting, logging and sandbox limits are identical. Because an equal cap is not
   an equal spend, we also compare at equal spend (section 10).
3. **History is tamper-evident.** The database rejects updates and deletes on the event log, and
   each event stores the hash of the previous one, so an edit made outside the application would
   be detected. A checkpoint is a position in the log; a retry is a new attempt that starts from
   it.

### Life of a run

| State | What happens | Next |
|---|---|---|
| `planning` | The planner writes the plan (variants with a plan call) | `coding` |
| `coding` | The code author writes a revision | `test_writing` after revision 1, else `executing`; `dispute` if it flags a test |
| `test_writing` | The test author writes the suite, once per run | `executing` |
| `executing` | The sandbox runs the suite against the latest revision | `ready_for_review` if all pass, else `feedback` |
| `feedback` | The test author writes a change request from the execution report | `coding`, or `failed` at the iteration limit |
| `dispute` | A flagged test is derived again without the code and kept or corrected | `executing` |
| `ready_for_review` | All agent tests pass. Product mode waits for a human; a benchmark run ends here | `exported`, or `coding` if the human requests changes |
| `exported` | The human approved and the bundle was written | End |
| `failed` | Iteration limit reached, output still malformed after the repair call, or a refusal by the model | End |
| `budget_exhausted` | Token cap reached at any step; the last complete revision is final | End |

```mermaid
stateDiagram-v2
    [*] --> Planning: with a plan call
    [*] --> Coding: without a plan call
    Planning --> Coding
    Coding --> TestWriting: first revision
    Coding --> Executing: later revisions
    Coding --> Dispute: a test is flagged
    TestWriting --> Executing
    Dispute --> Executing
    Executing --> ReadyForReview: all tests pass
    Executing --> Feedback: a test fails or times out
    Feedback --> Coding: budget left
    Feedback --> Failed: iteration limit reached
    Feedback --> BudgetExhausted: token cap reached
    ReadyForReview --> Exported: human approves
    ReadyForReview --> Coding: human requests changes
    Failed --> [*]
    BudgetExhausted --> [*]
    Exported --> [*]
```

- The token cap can end a run at any model call, not only after feedback.
- `single-oneshot` ends after its first revision.
- A process that is killed cannot record that it stopped. At startup the application finds runs
  whose log has no final event, shows them as interrupted, and can resume them from the last
  completed event.
- In benchmark mode there is no human gate: the last revision is scored.

## 7. Methodology

### Roles and handoffs

Roles exchange validated objects, not free text: `Plan`, `CodeRevision`, `TestSuite`,
`ExecutionReport`, `ChangeRequest`, `TestDispute`, `AcceptanceDecision`. A malformed handoff gets
one repair call, which counts against the budget; a second failure ends the run as failed.

| Role | Sees | Never sees |
|---|---|---|
| Planner | Task text, function signature | Hidden tests, reference solution |
| Coder | Task, signature, plan, change requests, execution reports | Hidden tests, reference solution |
| Tester | Task, signature, the plan's acceptance criteria, its own tests, execution reports | The implementation, the coder's prompt, the plan's implementation steps; hidden tests, reference solution |
| Scorer (not an agent) | Saved revisions, hidden tests | Its results never return to the agents |

The plan has two parts. The coder gets both; the tester gets only the acceptance criteria, so a
planner's idea of *how* to implement the function cannot shape the tests.

### The loop

1. The planner writes the plan.
2. The coder writes revision 1. The tester writes its test suite.
3. The orchestrator runs the tests against the revision in the sandbox.
4. If every test passes, the run is ready for review. Otherwise the tester receives the execution
   report and writes a change request: the failing tests, expected and actual values, and what to
   change. This call is paid from the same budget. The coder then writes the next revision.
5. The loop stops when the tests pass, at the iteration limit, or when the token cap is reached.

**Disputed tests.** A tester can write a test that contradicts the task. The coder may flag such a
test with a reason. The tester is then asked again for the expected value from the task and the
acceptance criteria only, without the coder's reason and without any code. The test changes only
if this fresh answer differs from the original. A test can be disputed once, and the same rule
applies in every variant. We keep the step only if, on the dev set, it removes more wrong tests
than correct ones ([protocol.md](protocol.md), section 5).

**Acceptance.**

- **Benchmark mode:** a run is solved when its final revision passes all hidden tests.
- **Product mode:** tests written by an agent are not independent checks on their own. The user
  may add acceptance checks at intake that no agent ever sees; they run once, after the loop has
  ended. A result is offered for review when all tester tests and all held-back checks pass, and
  it is exported only after human approval. Without held-back checks, the review page and the
  export report say "passed agent tests only, not independently verified" (decision 5 in section
  16).

**Prompt development.** Prompts are written and tuned on the dev set only. Every prompt has a
version id that is stored with each call. Each variant gets the same number of tuning rounds, and
the rounds are recorded in a tuning log in the repository.

### Why this is more than calling an API

A single API call returns code of unknown quality. Our work is what turns that into a verified
result and a fair experiment.

- **Role design under information limits:** a tester that writes tests without seeing the code,
  validated handoffs, and a rule for disputed tests.
- **Execution instead of agreement:** every revision and every test runs in a sandbox, and real
  failures drive the loop.
- **A controlled experiment:** five variants on one engine and one budget, hidden tests,
  repetitions, paired statistics, a comparison at equal spend, and every failure reported.
- **Product engineering:** an append-only, tamper-evident history with replay, resume and retry,
  and a human approval gate.

## 8. Technologies

| Choice | Why | Alternatives we rejected |
|---|---|---|
| Python 3.13 with `uv` | The benchmark and the generated code are Python; `uv` gives a locked, reproducible environment | |
| Own state machine | The loop has about ten states. Writing it ourselves keeps budget accounting and prompts fully visible and easy to explain | LangGraph (its checkpoints are state snapshots, not an audit log); CrewAI and AutoGen (hidden prompts and token overhead make equal budgets hard) |
| SQLite, append-only event log | One file, no server, enough for one user. Triggers and a hash chain make edits to history detectable | Postgres (a server to install with no benefit for one user); git as the store (awkward for structured results) |
| FastAPI + Jinja2 + HTMX | A real web application in one language and one process. The dashboard and the CLI call the same engine | Streamlit (reruns the script on each action, weak for long runs, diffs and approval); React (a second language and toolchain in the time available) |
| Docker for the sandbox | Blocks network access and enforces memory, CPU and process limits on Linux, and on macOS and Windows through Docker Desktop's Linux VM | Subprocess with OS limits (no portable way to block the network; memory limits unreliable on macOS); cloud sandboxes (need accounts and network, break local startup); WebAssembly (not full CPython) |
| Own LLM gateway with two adapters | Exact control over token accounting and logging; a second provider for anyone without a paid key | Calling SDKs directly from agents (no single point for the budget); a multi-provider library (an extra layer between us and the usage numbers) |
| Claude for official runs | A paid key has per-minute limits but no daily request cap, so a sweep of several thousand calls can finish in one session | Gemini free tier only (daily request limits are low and are not guaranteed) |
| pytest, ruff, import-linter, GitHub Actions | Tests, lint, and the hidden-data import contracts on every push | |

Claude Haiku 5.5 and Claude Sonnet 5.5 reject non-default values of `temperature`, `top_p` and
`top_k`, so we cannot lower the sampling temperature. We fix the effort level, log every call and
repeat each sweep three times.

## 9. Baselines and system variants

All variants use the same model, effort level, token cap, iteration limit, sandbox limits, gateway
and prompt templates.

| Variant | Roles | Description |
|---|---|---|
| `single-oneshot` | Single agent | One call that returns the function. No tests, no loop. The floor |
| `single-iter` | Single agent | One agent writes code and its own tests, sees sandbox results and revises. The main opponent of the team |
| `team-notester` | Planner, coder | Ablation without the tester role: the coder writes its own tests with the code in view |
| `team-noplanner` | Coder, tester | Ablation without the planner role |
| `team` | Planner, coder, tester | The full three-role loop with tests written without sight of the code |

The four iterative variants make the same sequence of calls from the same templates. They differ
in two switches only: whether there is a plan call, and whether the tests are written without
sight of the code. This lets us separate the effect of the planner from the effect of an
independent tester. The call sequence and what each call can see are in
[protocol.md](protocol.md), section 3.

## 10. Evaluation plan

This section is a summary. The full rules are in [protocol.md](protocol.md), which is frozen and
tagged before the first call on a held-out task.

### Protocol

- 100 held-out tasks, 5 variants, 3 repetitions: 1,500 runs. One model for all roles and variants.
- Every saved revision of every run is scored afterwards against the hidden tests, in the sandbox.
- All generation on held-out tasks finishes before any scoring of them starts.
- We report every failed task, grouped by cause. No examples are selected by hand.
- Before the official sweep, a dress rehearsal runs all five variants and the analysis script on
  the dev set.

### Primary result and decision rule

- A run is **solved** if its final revision passes every hidden test: the original MBPP asserts
  and the MBPP+ tests together.
- A variant's score is the share of solved runs, averaged over repetitions per task and then over
  tasks.
- The **primary comparison** is `team` minus `single-iter`. The verdict follows from the 95%
  confidence interval of that difference.

| Interval | Verdict |
|---|---|
| Entirely above 0 | The team is better. We state how many times more tokens it used |
| Entirely below 0 | The team is worse |
| Entirely within ±5 percentage points | Equivalent. If the team used more tokens, the answer is "merely higher API use" |
| Anything else | Inconclusive. We report the largest difference the interval rules out |

All four outcomes are reportable results. The ablations show which role, if any, carries a
difference.

**Equal cap is not equal spend.** A single agent often stops early, while the team pays for a
plan, a test suite and change requests. So we also report pass rate against tokens actually spent.
This costs no extra model calls: every revision is scored, and the ledger records the running
token count when each revision is saved. We call the team better at equal spend only at budgets
where it is ahead with a confidence interval that excludes zero. A higher pass rate bought with
more tokens is reported as exactly that, with both numbers.

**Fallback for requirement E6.** If the roles add nothing over `single-iter`, the improved
pipeline we report is `single-iter` over `single-oneshot` (executed tests and bounded revision),
together with the product design: evidence bundle, approval gate and tamper-evident history.

### Metrics

| Metric | Definition |
|---|---|
| Hidden-test pass rate (primary) | Share of solved runs, as above. Also reported per suite |
| Valid-code rate | Share of runs whose final revision parses, loads in the sandbox, and defines a function with the expected name that accepts the arguments the hidden tests pass |
| Regression rate | Revision level: share of revisions after the first that fail a hidden suite the previous revision passed. Task level: share of runs where an earlier revision was solved and the final one is not. Variant level: tasks solved by `single-iter` but not by `team`, and the reverse |
| Iterations | Revisions per run, and the share of runs solved by revision *k* |
| Cost | Input and output tokens and USD per run; total spend divided by solved runs |
| Collaborative overhead | Share of tokens spent in plan, test, change-request and dispute calls, and the ratio of total tokens, `team` to `single-iter` |
| Execution cost | Sandbox executions and wall-clock seconds per run |
| Agent-test quality (secondary) | Share of agent-written tests that the reference solution passes; runs that ended with all agent tests passing but are not solved, and the reverse |
| Stop reasons (secondary) | Per variant: tests passed, iteration limit, token cap, malformed output, refusal |

The course names these measures and leaves their definition to us (decision 3 in section 16).

### Statistics

- The unit is the task. Repetitions of a task are averaged first.
- Confidence intervals come from a paired bootstrap over tasks, with a paired permutation test as
  a cross-check.
- One primary comparison; two secondary comparisons (`team` against each ablation) with a
  correction for multiple tests; everything else is descriptive.
- With 100 tasks we expect to detect a true difference of roughly 8 to 10 percentage points or
  more. A smaller difference will probably come out as inconclusive, and we will say so.
- To make an inconclusive result less likely, the same frozen protocol is run on the extension set
  if budget and time allow, as a secondary analysis. The 100 held-out tasks stay the primary
  result.

### The model

The benchmark model is Claude Haiku 5.5, for cost: the full protocol on Claude Sonnet 5.5 does not
fit our budget (section 15). A v0.1 pilot runs the one-shot baseline on the dev set with both
models. It does not choose the model; it measures how much room for improvement Haiku leaves. If
one-shot already solves more than 90% of the dev tasks, we run the study anyway and report the
ceiling.

Mixing models between roles would confound the role effect with the model effect, and token
budgets of different models are not comparable. Benchmark mode therefore rejects per-role models.
Two extensions are on the roadmap, not in the core plan: a control run on a stronger model, and a
mixed-model team with budgets matched in USD.

### Validity checks and limits

- **Leak audit** after every sweep. A real leak invalidates the sweep; memorised material is
  counted separately and reported.
- **Contamination:** MBPP is probably in the training data. It helps the one-shot agent most. We
  compare variants on one model, make the combined suite primary and report memorisation.
- **Same model in every role:** the tester cannot see the code, but it shares the coder's blind
  spots. Its tests are blind, not statistically independent.
- **Shared plan:** a planner mistake reaches both the coder and the tester.
- **Built-in thinking:** the model already plans inside each call, so the planner is tested
  against a model that plans anyway. The result holds for this model and effort level.
- **Task size:** single short functions leave little for planning to add. We claim nothing beyond
  them.
- **Ceiling:** strong models solve most MBPP tasks at once. The MBPP+ tests reduce this; we report
  it if it remains.
- **Non-determinism:** three repetitions and confidence intervals.

### Product acceptance

The product is accepted when all of these hold:

- 5 of 5 journeys in section 11 pass in CI on the integrated system.
- Every sandbox limit test passes.
- The leak audit of the official sweep reports no leak.
- 100 held-out tasks times 5 variants times 3 repetitions are scored, within the USD cap.
- At least three people outside the team have used the product: each completes two tasks while
  thinking aloud; we log their difficulties, reproduce every critical defect, and ship at least
  one improvement or document why we did not change something. Records go to `docs/usability/`.

## 11. User journeys

J1 to J5 are the five required journeys. Each has a fixed task text and a recorded LLM session in
`tests/journeys/fixtures/`, replayed by a scripted LLM, so input and outcome are identical on
every run. The tasks are our own and are not taken from the benchmark. J1 to J3 are also shown
live with a real model at the demonstration. A live model never gives the same output twice, so
a recorded session is how we get "reproducible inputs and expected outcomes" (decision 7 in
section 16).

### J1. From task to approved export

- **Input:** "Write a function `is_palindrome(s: str) -> bool` that ignores case and
  non-alphanumeric characters." Fixture `j1_palindrome.json`.
- **Steps:** submit an empty specification, then an oversized one; submit the task; watch the run;
  open the review page; approve; export; restart the application and open the project.
- **Success criteria:**
  - The empty and the oversized specification are rejected with a message, and no run is created.
  - The run reaches "ready for review" within the token cap and the iteration limit.
  - The dashboard shows the plan, at least one code revision and a test suite with all tests
    passing.
  - Export is impossible before approval.
  - The export bundle contains the code, the tests, the test report and the provenance (model,
    prompt versions).
  - Re-running the exported tests in the sandbox reproduces the report.
  - After the restart the task is listed in its project with its full history.

### J2. Failing implementation, tester feedback, corrected patch

- **Input:** "Write a function `parse_duration(s: str) -> int` that converts strings such as
  `"1h30m"`, `"45s"` or `"2h"` into seconds." Fixture `j2_duration.json`: revision 1 fails for
  inputs without a minutes part; revision 2 is correct.
- **Steps:** submit, open the failed execution, read the change request, open the diff, open the
  review page, approve, export.
- **Success criteria:**
  - The failing test is shown with expected and actual values.
  - A change request from the tester is stored and linked to revision 2.
  - The diff between revisions 1 and 2 is visible, and revision 2 passes all tests.
  - The review page shows the diff and the acceptance record: checks passed, approver, time and
    reason.
  - The export bundle contains both revisions and the change request.
  - Both revisions remain in the history, and the hash chain verifies.

### J3. Sandbox timeout

- **Input:** "Write a function `count_digits(n: int) -> int` that returns the number of decimal
  digits of `n`, ignoring the sign." Fixture `j3_digits.json`: revision 1 never terminates for
  negative numbers; revision 2 is correct.
- **Steps:** submit, watch the execution step, open the next revision.
- **Success criteria:**
  - The container is stopped within the time limit plus 2 seconds.
  - The result is recorded as `timeout`, not as a crash.
  - The home page answers within 1 second while the container is being stopped.
  - No container is left running afterwards.
  - The coder receives the timeout as feedback; revision 2 passes and the run reaches "ready for
    review".

### J4. Interrupted run and recovery

This is the failure and recovery case.

- **Input:** the J1 task and fixture; the application process is killed after the second LLM call.
- **Steps:** restart the application, open the run, press "Resume".
- **Success criteria:**
  - After the restart the run is shown as "interrupted", with everything completed so far intact.
  - The run continues from its last completed event and finishes.
  - No LLM call made before the interruption is repeated: the total number of calls equals that of
    the uninterrupted J1 run.
  - The hash chain verifies.

### J5. Replay a failure and retry from a checkpoint

- **Input:** the J2 task with fixture `j5_duration_failed.json`, in which no revision passes and
  the run ends "failed" at an iteration limit of 2, and a second recorded session for the retry.
- **Steps:** open the failed attempt, press "Replay" on its last execution, then "Retry from here"
  at the checkpoint after the plan.
- **Success criteria:**
  - The replay re-executes the saved code and tests in the sandbox and yields the same result per
    test, without any LLM call.
  - The retry creates a new attempt that is linked to the original and reuses its plan.
  - Both attempts stay visible in the project, and the original is unchanged.

### J6 (stretch goal). Compare system variants

- **Input:** five dev-set tasks.
- **Steps:** run a small sweep over all five variants from the CLI and generate the report.
- **Success criteria:** every run stays within the cap; the report shows pass rate, tokens and
  cost per variant; the leak audit reports no leak.

## 12. Milestones

Presentations take place in the last two weeks of the semester. The exact dates are not announced
yet. Everything a presentation needs is planned to be ready by 17 January 2027, and the week after
that is a buffer. If the presentations come earlier, we show the latest release.

On 2026-12-28 the dates of v0.2 (2026-12-27) and v1.0 (2027-01-03) moved by two weeks, because v0.1
came out late and the holidays followed.

| Release | Date | Content | Reproducible evidence |
|---|---|---|---|
| v0.1 feasibility and baseline | 2026-12-23 | Data download and split, Docker sandbox, hidden-test harness, reference check, frozen task lists, LLM gateway with budget, event log, the one-shot baseline, scorer, pilot, a first dashboard page | One command runs the one-shot baseline on five dev tasks and prints scores |
| v0.2 integrated workflow | 2027-01-10 | The loop with all four iterative variants, resume, replay and retry, the dashboard with history, diffs, approval and export, leak audit, dress rehearsal, frozen protocol | Journeys J1 to J5 pass; the dress-rehearsal report can be regenerated |
| v1.0 tested product and evidence | 2027-01-17 | Official sweep with ablations, usability review, evaluation report, final README | The report can be regenerated from the stored logs and scores |

| Week | Focus |
|---|---|
| Nov 30 to Dec 6 | Proposal agreed and committed, CI, settings, data download and split, sandbox |
| Dec 7 to 13 | Engine core, gateway, ledger, logs |
| Dec 14 to 20 | Hidden-test harness, reference check and frozen task lists, one-shot baseline, scorer, first dashboard page |
| Dec 21 to 27 | Pilot, **v0.1** (Dec 23); first steps of the loop engine |
| Dec 28 to Jan 3 | Holidays, reduced pace: loop engine, leak audit |
| Jan 4 to 10 | The four iterative variants, prompt development on the dev set, resume, replay and retry; dashboard: intake, timeline, revisions and diffs, review, approval, export; journey tests; dress rehearsal; protocol frozen; **v0.2** |
| Jan 11 to 17 | Official sweep, scoring, analysis, evaluation report; usability sessions (participants are recruited in early December) and fixes; final README; **v1.0** |
| Jan 18 to 24 | Buffer: extension set, remaining fixes, a rehearsal in which each member explains every part |

Each release gets a tag, a short change log and a `PROGRESS.md` entry.

The iterative single agent is built in v0.2 together with the team, because all four iterative
variants are one loop with shared templates. Building them together also gives every variant the
same amount of tuning before the official sweep.

## 13. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Hidden tests leak into a prompt | The main result is invalid | Separate folders, import contracts in CI, scoring as a separate command, leak audit after every sweep, budget for one rerun |
| Budgets are equal on paper only | The comparison is meaningless | One gateway and one ledger for all variants; shared templates; pass rate reported against tokens actually spent |
| Choices made after seeing held-out results | The result cannot be trusted | Protocol frozen and tagged before the first held-out call; dress rehearsal on the dev set; written rerun rule |
| No visible difference between variants | Inconclusive result | MBPP+ tests, three repetitions, extension set; the decision rule names "inconclusive" as an outcome |
| Generated code harms the host | Lost data, unsafe demo | Docker with no network, read-only filesystem, non-root user, dropped capabilities, resource limits; generated code never runs on the host |
| Tester writes wrong tests | Correct code is rejected | Dispute step with a blind second derivation; agent-test quality metrics |
| Coder and tester share one model's blind spots | Wrong code passes its tests | Hidden tests decide in the benchmark; held-back checks and the "agent tests only" label in the product |
| Scope is too large for the time | Unfinished product or missing evaluation | Evaluation infrastructure first; a first dashboard page already in v0.1; the cut list below |
| Holiday weeks: members or usability participants unavailable | Slipped v0.2 or missing usability review | Availability agreed in the first week; participants recruited in early December; sessions in the week of Jan 11 |
| Presentation dates are not known yet | Too little time for v1.0 | Everything a presentation needs is ready by Jan 17; from Jan 10 we can show v0.2, before that v0.1; the week of Jan 18 is a buffer |
| API cost or rate limits | Sweeps cannot finish | Token cap per run, USD cap per sweep, spend limit on the workspace, resumable sweeps, scripted LLM in tests |
| The API credit belongs to one member | Official runs depend on one person | A dedicated key with a spend limit, shared with the team for the sweep weeks; the Gemini adapter as a fallback for development |
| Live demo fails (network, provider) | Poor presentation | Recorded sessions can be replayed without network; a pre-run demo database |
| One member cannot explain a part | A weak answer at the presentation | Cross-review of every pull request, a weekly walkthrough, module docstrings, the glossary |
| Docker behaves differently on a teammate's machine | Lost time | Pinned image, integration tests in CI, setup notes in the README |

**Cut list.** If time runs short, we drop in this order: the Gemini adapter; the extension set;
the dispute step; retry from any point (two fixed checkpoints remain: after the plan and after the
tests); the first dashboard page in v0.1 (the dashboard then starts in v0.2).

## 14. Responsibilities

**Status: proposed by Ivan Logutov on 2026-11-28.** The team confirms or changes this split at its
first meeting; a change is made in this file and recorded in `PROGRESS.md`. Everyone reviews code
outside their own area, and every pull request is reviewed by a member who does not lead that
area.

| Area | Lead | Reviewer |
|---|---|---|
| Orchestrator, agents and prompts, LLM gateway and budget, storage | Ivan Logutov | Artur Yurchenko |
| Sandbox, benchmark data pipeline, scoring, evaluation harness and report | Artur Yurchenko | Wai Yan Tun |
| Dashboard, review and export, journey tests, usability review | Wai Yan Tun | Ivan Logutov |
| Proposal, protocol, `PROGRESS.md` (weekly owner rotates), final report, presentation | All | All |

All three members are available in both presentation weeks.

## 15. API cost and compute budget

List prices at the time of writing, per million tokens: Claude Haiku 5.5 at USD 0.10 input and
0.50 output, Claude Sonnet 5.5 at USD 2 input and 10 output.

The cap is on total tokens, so the safe bound for a run is the cap times the output price. The
expected cost assumes two thirds input and one third output at the full cap; most runs finish
below the cap, so real cost is lower still.

| Runs | Tokens at the cap | Haiku 5.5: bound | Haiku 5.5: expected | Sonnet 5.5: bound |
|---|---|---|---|---|
| One repetition: 100 tasks, 5 variants | 15 million | USD 7.50 | USD 3.50 | USD 150 |
| Official sweep: 3 repetitions | 45 million | USD 22.50 | USD 10.50 | USD 450 |
| Extension sweep: at most 241 tasks, 3 repetitions | 108 million | USD 54 | USD 25 | not planned |
| Dress rehearsal: 30 dev tasks, 3 repetitions | 13.5 million | USD 6.75 | USD 3.15 | not planned |

**Available:** USD 200 of Claude API credit provided by a team member. There is no university
funding.

| Purpose | Limit |
|---|---|
| One-shot pilot on the dev set, both models, at a reduced cap of 10,000 tokens | USD 10 |
| Prompt development and integration tests on dev tasks | USD 30 |
| Dress rehearsal | USD 10 |
| Official sweep | USD 25 |
| One full rerun of the official sweep, if the rerun rule applies | USD 25 |
| Extension sweep | USD 55 |
| Reserve | USD 45 |

**Guards:**

- A token cap per run, enforced by limiting the response length of every call.
- A sweep refuses to start if its bound exceeds its USD cap.
- A spend limit on the API workspace, and a dedicated key for official sweeps.
- Resumable sweeps that never pay twice for a completed call.
- A scripted LLM in unit tests and CI, which costs nothing.

**Compute:** laptop CPUs and Docker. No GPU. The official sweep means about 1,500 runs, several
thousand LLM calls and several thousand container starts. Runs execute a few at a time, and the
gateway stays below the provider's per-minute limits.

## 16. Decisions where the requirements leave room

The course requirements leave several points open. We read that as room for the team to decide.
These are the decisions that shape the project, each with its reason. The full list is in
[requirements.md](requirements.md).

| # | Open point | Our decision | Why |
|---|---|---|---|
| 1 | What "matched budget" means | The same cap on total tokens per run for every variant, plus a comparison at equal tokens actually spent | With a cap alone, the team could win simply by spending more. The course asks whether collaboration is a real improvement "or merely higher API use" |
| 2 | Task texts rarely name the function that the hidden tests call | Agents see the function name and the parameter names, copied from the `def` line of the reference solution, and nothing else from the hidden side | Without the name, correct code would fail the hidden tests for a naming reason, which measures nothing. The usual MBPP prompt shows a test, which reveals more than a name. The split can also produce records without signatures |
| 3 | Regression rate, execution cost, collaborative overhead and valid code are not defined | We define them in section 10 and in the protocol, and freeze the definitions before any held-out run | The course names the measures and leaves the definitions to the team. Fixing them in advance means they cannot be chosen after the results are in |
| 4 | Which LLM provider | Claude with a paid key for the official runs; a Gemini adapter so that anyone can run the application with a free key | The requirements allow affordable APIs and name no provider. Free-tier request limits cannot carry a sweep of several thousand calls |
| 5 | "Independent checks" for a user's own task, where no hidden tests exist | Checks the user supplies and no agent sees. Without them the result is labelled "passed agent tests only" | The course separates independent scoring from agent-generated tests, so the tester's own tests cannot be the independent check |
| 6 | "Additional generated or fault-oriented tests" | The published MBPP+ tests as extra hidden tests, and the tester's own adversarial tests inside the loop | The MBPP+ tests were generated to catch wrong solutions that the original asserts let through. They are public and reproducible |
| 7 | "Reproducible inputs and expected outcomes" with a model that is not deterministic | Journey tests replay recorded model sessions; three journeys are also shown live | A recording is the only way to get the same failure on every run |
| 8 | Presentation dates | Everything a presentation needs is ready by 17 January 2027. If the presentations come earlier, we show the latest release | The exact dates are not announced. The plan was 3 January; on 2026-12-28 it moved by two weeks |
| 9 | Where the demonstration runs | On our own laptop with Docker. Recorded sessions and a pre-run database work without internet | A provider or network failure must not stop the demonstration |

## 17. Glossary

| Term | Meaning |
|---|---|
| Task | A short specification of one Python function. A benchmark task comes from MBPP; a user task is typed into the dashboard |
| Variant | One configuration of the engine. There are five (section 9) |
| Run | One execution of one variant on one task, from start to a final state. A run has one token budget |
| Revision | One version of the code within a run. Revision 1 is the first |
| Iteration limit | The largest number of revisions a run may produce |
| Token cap | The largest number of tokens, input plus output, a run may use |
| Attempt | In the product, one run in the history of a task. A retry creates a new attempt |
| Checkpoint | A position in a run's event log from which the run can be resumed or a new attempt started |
| Repetition | One pass of every variant over every task in a list |
| Sweep | All repetitions of every variant over one task list, or over the first tasks of the dev list. The official sweep is 1,500 runs |
| Held-out, dev, extension | The three frozen task lists (section 5) |
| Hidden tests | The benchmark's tests for a task. Agents never see them; only the scorer runs them |
| Handoff | A validated, structured object that one role passes to another |
| Gateway | The single module through which every model call passes |
| Ledger | The gateway's running count of the tokens a run has used |
| Event log | The append-only list of everything that happened in a run |
| Hash chain | Each event stores a fingerprint of the previous one, so a later edit is detectable ("tamper-evident") |
| Content-addressed | A file is stored under the fingerprint of its content, so identical content is stored once and cannot change silently |
| Provenance | Which model, parameters and prompt version produced an artifact |
| Import contract | A rule, checked by a linter, about which packages may import which |
| Scripted LLM | A stand-in for the model in tests. It replays a hand-written or recorded session and costs nothing |
| Leak | Hidden material in a part of a prompt that our own code wrote |
| Memorisation | The model reproducing hidden material on its own, from its training data |

# Implementation plan

How we build v0.1, who builds what, the interfaces between the parts, and the rules every
contributor follows: people and AI assistants alike. **If you are an AI assistant, read this file
after `AGENTS.md` and before you change anything.**

- What to build and when it is done: [backlog.md](backlog.md) (acceptance criteria per item).
- Why it is built this way: [proposal.md](proposal.md). Evaluation rules: [protocol.md](protocol.md).
- This file: the order of work, the owners, the contracts between modules, and how a change gets
  from a branch into `main` with as little review effort as possible.

This file changes only when the order, the owners, a contract or a rule changes. Day-to-day
status lives in GitHub issues and in the header line of each backlog item, not here.

## 1. Where we are

| Date | State |
|---|---|
| 2026-11-29 | Proposal, protocol, requirements, backlog and an empty package skeleton are on `main`. Every module is a stub with a docstring. |
| 2026-12-04 | All three members have access to the repository. No backlog item is started. This plan is added. |
| 2026-12-14 | The repository is public. GitHub enforces the rules for `main` (section 7). |

v0.1 was released on **2026-12-23**, after two earlier dates were missed. On 2026-12-13, B-07 to
B-09 and the items that depend on them were still open; on 2026-12-22, B-09, B-16 to B-19, B-21 and
the last criterion of B-01 were still open. v0.2 was due on 2026-12-27 and was missed too: B-22 to
B-33 were still open. On 2026-12-28 both remaining dates moved by two weeks, because v0.1 came out
late and the holidays followed: v0.2 is due on **2027-01-10** and v1.0 on **2027-01-17**. The three
areas run in parallel from day one. Parallel work only fits together if the interfaces are fixed
first: section 4 fixes them, and the first pull request (step 0) puts them into code.

## 2. Owners

The areas follow proposal section 14. The lead of an area owns its design decisions; the reviewer
reviews every pull request in it.

| Member | GitHub | Leads | Reviews |
|---|---|---|---|
| Ivan Logutov | `VanishJr` | Orchestrator, agents and prompts, LLM gateway and budget, storage, domain types, CLI skeleton | Dashboard |
| Artur Yurchenko | `GreenDEins` | Sandbox, benchmark data, scoring, evaluation harness | Orchestrator, agents, LLM, storage |
| Wai Yan Tun | `Waiyan172` | Dashboard, review and export, journey tests, usability | Sandbox, data, scoring, evaluation |

v0.1 items per member. This is a proposal for balancing the load; change it by reassigning the
GitHub issue.

| Member | v0.1 items |
|---|---|
| Ivan | step 0 (contracts), B-01, B-03, B-10, B-11, B-12, B-13, B-14, B-15, B-16, B-19, B-21 (from 2026-12-23) |
| Artur | B-05, B-06, B-07, B-08, B-09, B-17, B-18 |
| Wai Yan | B-02, B-04, B-20, B-21 (change log and README, #92) |

B-04 lies in Artur's area but has no dependency on anything else, so Wai Yan can start it at once.
Artur reviews it.

## 3. Schedule to v0.1

Dates are the latest day a pull request should be open. Arrows are hard dependencies.

| Days | Ivan | Artur | Wai Yan |
|---|---|---|---|
| Dec 4–5 | **Step 0: contracts PR** (section 4), B-01 CI | Read sandbox section; start B-06 against the contract | B-02 repository settings; start B-04 |
| Dec 6–8 | B-03 settings, B-10 domain and state machine, B-11 storage | **B-06 sandbox** (biggest risk) | B-04 → hand to Artur; start B-20 on fakes |
| Dec 8–9 | B-12 gateway and scripted LLM, B-14 budget, B-15 call log | B-05 split (needs B-04) | B-20 pages against the fake read model |
| Dec 10 | B-13 Claude adapter | | B-20 continued |
| Dec 17–18 | Read model (#55), dev-list check of `devteam run` (#76) | **B-07 harness** (needs B-06) | B-20 continued |
| Dec 19 | | B-08 reference check → **B-09 freeze** | Wire B-20 to the real engine |
| Dec 20 | B-16 prompt templates (only after B-09) | B-17 scorer, B-18 sweep runner | B-20 finished |
| Dec 21 | B-19 pilot (paid, needs a member's OK) | Support pilot scoring | Release notes and README for B-21 |
| Dec 23 | Tag `v0.1` | | B-21 release checklist |

Gates that may not be skipped:

- **No prompt template before B-09 is merged.** `src/devteam/agents/prompts/` holds only its
  README until the frozen lists are on `main` (backlog B-09, protocol section 2).
- **No paid call without a member's explicit OK** (AGENTS.md rule 8). This covers tests marked
  `live` and B-19.
- **B-06 must prove every limit with a test** before B-07 relies on it.

If we fall behind, drop in this order: B-20 (P1), the Gemini adapter (already v0.2), polish in
B-02. Never drop B-06 to B-09, B-14, B-17 or B-19.

## 4. Contracts between modules

These are the seams where one member's code calls another's. They are written here as Python
signatures so that each member can build and test against them before the other side exists.
Step 0 commits exactly these types and protocols, with no logic, so everyone imports the same
names.

**Changing a contract** needs a small separate pull request that touches only the contract, is
labelled `contract`, and is approved by the lead of every area that uses it. Inside your own area
you are free.

All handoff types are immutable Pydantic models (`frozen=True`). Pydantic is chosen because it
validates handoffs, gives the LLM output schema for free, and reads settings from the environment
(`pydantic-settings`).

### 4.1 Execution: domain types (owner Ivan) used by the sandbox (owner Artur)

In `devteam.domain.models`:

```python
TestOutcome = Literal["pass", "fail", "error", "timeout", "not_run"]
EndReason = Literal["completed", "timeout", "out_of_memory", "output_limit", "crashed"]


class TestCase(BaseModel):
    test_id: str  # unique inside one execution
    source: str  # Python statements run after the code is loaded
    expect_final_line: str | None = None  # if set, the test passes only if its stdout ends with it


class TestResult(BaseModel):
    test_id: str
    outcome: TestOutcome  # fail = AssertionError, error = any other exception
    message: str  # exception type and text, cut to 2,000 characters
    stdout: str
    truncated: bool  # output was cut at the output limit
    duration_s: float


class ExecutionReport(BaseModel):
    load_error: str | None  # the code itself did not load (syntax error, import ...)
    results: list[TestResult]  # one per TestCase, in order
    end_reason: EndReason
    duration_s: float
    image: str  # sandbox image tag and digest
```

- With an empty test list an execution only loads the code. B-20 uses this.
- `expect_final_line` is how the scorer checks that the MBPP+ script ran to its end (backlog
  B-07). The sandbox knows nothing about MBPP; the rule stays in `devteam.scoring`.
- Test outcomes are recorded per test; a timeout marks the running test `timeout` and later tests
  `not_run`.

### 4.2 Sandbox protocol (owner Artur)

In `devteam.sandbox.base`:

```python
@dataclass(frozen=True)
class SandboxLimits:
    timeout_s: float = 10  # wall clock for the whole execution
    memory_mb: int = 256
    cpus: float = 1
    pids: int = 64
    scratch_mb: int = 16
    output_mb: int = 1


class Sandbox(Protocol):
    def execute(
        self, code: str, tests: Sequence[TestCase], limits: SandboxLimits
    ) -> ExecutionReport: ...
```

- `DockerSandbox` in `docker_runner.py` and `FakeSandbox` in `fake.py` implement it.
  `FakeSandbox` returns scripted reports and never runs code (AGENTS.md rule 3).
- `SandboxLimits` has defaults, so B-06 does not wait for B-03. B-03 later builds the limits from
  the settings; scoring passes its own `timeout_s`.

### 4.3 Public task data (owner Artur) used by the engine (owner Ivan)

In `devteam.domain.models` (the type) and `devteam.benchmark.public` (the loader):

```python
class FunctionSignature(BaseModel):
    name: str
    parameters: list[str]  # as written in the def line, defaults included: ["s", "n=2"]


class PublicTask(BaseModel):
    task_id: int
    text: str
    signature: FunctionSignature | None  # None only in the fallback mode of B-05


def load_public_task(task_id: int) -> PublicTask: ...
def load_task_ids(split: Literal["heldout_100", "dev", "extension"]) -> list[int]: ...
```

- `PublicTask` has no field that could hold tests or solutions, and the test of B-05 asserts it.
- The hidden record format is private to `devteam.scoring.hidden_store` and `devteam.benchmark.split`.
  Nothing on the run-time side may know it.

### 4.4 LLM gateway (owner Ivan) used by agents (owner Ivan)

In `devteam.llm.client`. Only Ivan's area uses it in v0.1; written down so the scripted LLM and
the leak audit agree on the shape.

```python
PartOrigin = Literal["template", "task_field", "model_output", "sandbox_output"]


class RequestPart(BaseModel):
    origin: PartOrigin
    text: str


class LLMRequest(BaseModel):
    role: Literal["planner", "coder", "tester", "single"]
    call_kind: Literal["plan", "code", "tests", "change_request", "revise", "dispute", "repair"]
    prompt_version: str
    parts: list[RequestPart]
    output_schema: dict | None


class TokenUsage(BaseModel):
    input_tokens: int
    output_tokens: int  # thinking tokens included
    cached_input_tokens: int = 0


class LLMResponse(BaseModel):
    text: str
    usage: TokenUsage
    model_id: str  # as returned by the provider
    stop: Literal["end", "max_tokens", "refusal"]


class LLMClient(Protocol):
    def complete(self, request: LLMRequest, max_output_tokens: int) -> LLMResponse: ...
```

### 4.5 Engine and read model (owner Ivan) used by the dashboard (owner Wai Yan)

The dashboard never talks to the database or to the agents directly. It calls two small modules:

```python
# devteam.orchestrator.engine
def start_run(spec: TaskSpec, variant: str = "single-oneshot") -> str: ...  # returns run_id


# devteam.storage.queries  (read-only, built from the event log)
class RunSummary(BaseModel):
    run_id: str
    task_title: str
    variant: str
    state: str  # a state name from proposal section 6, or "interrupted"
    tokens_used: int
    started_at: datetime


class RunDetail(RunSummary):
    events: list[dict]  # event type, time and payload, in order
    revisions: list[str]  # code of each revision, oldest first
    last_execution: ExecutionReport | None
    provenance: dict  # model id, prompt version, tokens per role


def list_runs() -> list[RunSummary]: ...
def get_run(run_id: str) -> RunDetail: ...
```

- Until B-10 and B-11 land, Wai Yan builds the pages against a fake implementation of these two
  modules in `tests/`, then switches to the real ones.
- `TaskSpec` is defined in step 0 with its validation (B-10), following the intake row of proposal
  section 3: a non-empty specification of at most 4,000 characters, an optional
  `FunctionSignature`, optional visible examples (shown to agents) and optional held-back checks
  (never shown to agents). The 4,000 is our starting value; B-10 may change it with a reason.

### 4.6 Settings (owner Ivan)

`devteam.config.Settings` reads `.env` (B-03). Every variable is listed in `.env.example`. Any
module that needs a setting receives the value as a parameter or reads `Settings`; nobody reads
`os.environ` directly. There is no setting for the raw or hidden data folders on the run-time
side (AGENTS.md rule 1).

### 4.7 CLI (owner Ivan, extended by everyone)

Step 0 turns `devteam.cli` into an `argparse` program with one function per subcommand. To add a
subcommand you add one function and one registration line; the function imports what it needs
inside its body, so `run`, `eval` and `serve` never load scoring code. `demo` needs both sides, so
it starts `eval`, `score` and `report` as separate processes and imports neither.

## 5. Step 0: the contracts pull request

Owner Ivan, opened by 2026-12-05, reviewed by Artur and Wai Yan together.

- Adds `pydantic` and `pydantic-settings` with `uv add`.
- Writes the types and protocols of section 4 with docstrings and no logic, plus `FakeSandbox` and
  a fake read model good enough for tests.
- Turns `cli.py` into the `argparse` skeleton.
- Adds the `contract` label on GitHub.
- Tests: the types validate and reject bad input; `PublicTask` has no test or solution field;
  both import contracts still pass.

## 6. How to work on an item

### Before you start

1. `git pull` on `main`. Read `AGENTS.md`, this file and the backlog item.
2. Check what is in flight: `gh issue list --milestone v0.1` and `gh pr list`. Do not start an
   item assigned to someone else.
3. Assign the issue to yourself and create a branch `b06-sandbox`, `b20-dashboard` and so on.
4. For `src/devteam/scoring/`, `src/devteam/benchmark/` and `src/devteam/llm/budget.py`, plan
   first and write the plan into the pull request before writing code (CLAUDE.md).

### While you work

- **One backlog item per pull request.** Aim for less than 400 changed lines without tests. Split
  larger items into steps that each leave `main` working.
- **Stay in your files.** Change only the modules of your item, its tests and its docs. Allowed
  outside that: one registration line in `cli.py`, `pyproject.toml` and `uv.lock` through
  `uv add`, the item's header line in `backlog.md`. Anything else is a contract change (section 4)
  or another member's area.
- **Test the acceptance criteria, not the implementation.** Name each test after the criterion it
  proves. Unit tests use the fake sandbox and the scripted LLM: no network, no Docker, no provider
  (AGENTS.md rule 11). Docker tests are marked `docker`.
- **Write for the person who has to explain it.** Module docstring, short functions, no clever
  tricks. Use the glossary terms of proposal section 17.
- **A conflict in `uv.lock`** is resolved by rebasing on `main` and running `uv lock` again, never
  by editing the file.

### Stop and ask the area lead

An assistant stops and asks its human, and the human asks the area lead, when:

- a contract in section 4 does not fit;
- a guard is in the way: import contracts, files in `splits/`, budgets, sandbox limits, the
  protocol (AGENTS.md rule 7);
- an acceptance criterion looks wrong or cannot be met;
- the work would need a paid call, or would read anything in `data/raw/` or `data/hidden/`;
- the item turns out to need more than about a day more than planned.

Do not work around any of these. Write down what you found in the issue.

### Before you open the pull request

Run these and paste the summary lines into the pull request:

```bash
uv run ruff check . && uv run ruff format --check .
uv run lint-imports
uv run pytest                 # plus `uv run pytest -m docker` for sandbox and scoring work
```

Then let your assistant review its own diff (in Claude Code: `/code-review`), fix what it finds,
and say in the pull request which findings you did not fix and why.

The pull request template asks for the rest: the backlog item, each acceptance criterion with
the test or output that proves it, a short "how it works" for the reviewer, and what was not
done.

## 7. Review

The goal is that a reviewer checks decisions and evidence, not every line.

| Change | Reviewers |
|---|---|
| Inside one area, no guarded path | The area's reviewer from section 2 |
| Guarded path: `scoring/`, `benchmark/`, `llm/budget.py`, `pyproject.toml`, `splits/`, `docs/protocol.md` | The area's reviewer and one more member (CODEOWNERS, B-02) |
| Contract change (section 4) | The lead of every area that uses the contract |

What a reviewer checks, in this order:

1. Every acceptance criterion has evidence, and the tests really test it.
2. The diff stays inside the item's files.
3. No guard is weakened and no hidden data reaches the run-time side.
4. The "how it works" section matches the code, and the reviewer could explain it.

If a pull request fails 1 or 2, send it back without reading further. Merge with "Rebase and
merge" only, after CI is green. The author merges.

### What GitHub enforces

The repository is public since 2026-12-14, so GitHub can enforce part of these rules. Two rulesets
protect `main`:

- **Pull request with one review.** Every change reaches `main` through a pull request with one
  approving review from a member with write access. The author's own approval does not count, and
  only "Rebase and merge" is offered.
- **Green CI, no force push.** The `checks` job of CI must pass before a merge, and `main` cannot
  be force-pushed or deleted. Nobody can bypass this ruleset.

Ivan, as repository owner, may merge a pull request without the approving review. GitHub lets the
repository admin bypass the first ruleset through a pull request, never by a direct push to
`main`.

GitHub does not know our areas, so it cannot tell which member has to review. Who reviews follows
the table above. For a guarded path, CODEOWNERS (B-02) requests the other members as reviewers.

## 8. Keeping everyone informed

- **Issue first.** Each backlog item is one GitHub issue in milestone v0.1, v0.2 or v1.0. Comment
  in the issue when you start, when you are blocked, and when you hand something over.
- **Backlog header line.** The pull request that closes an item fills in Owner, Issue, PR, Closed
  and Done by in `backlog.md`.
- **`PROGRESS.md`.** One dated entry per week, written by the member whose turn it is (proposal
  section 14). It says who did what. Past entries are never changed.
- **This file.** Updated only when the order, the owners, a contract or a rule changes, in its own
  pull request.

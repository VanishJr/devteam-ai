# DevTeam AI

Three LLM agents, a planner, a coder and a tester, will turn a short programming requirement into
a Python function that has actually been executed and checked, not just agreed upon.

> **Status (2026-12-23): v0.1 in progress.** Benchmark data, the sandbox, the hidden-test
> harness, the budgeted LLM gateway, the run engine, the scorer, the sweep runner, the one-shot
> agent with its prompt templates and a first dashboard page work, and the one-shot pilot on the
> dev set has run (backlog B-19). The release itself (B-21) completes v0.1. What each release
> contains is in [CHANGELOG.md](CHANGELOG.md); weekly progress is in [PROGRESS.md](PROGRESS.md).

## What it will do

1. You submit a small programming specification in a web dashboard.
2. The **planner** breaks it into steps and acceptance criteria.
3. The **coder** writes the function.
4. The **tester** writes normal and adversarial tests without seeing the implementation. The
   application runs them in an isolated sandbox.
5. The tester turns failed tests into concrete change requests for the coder. The loop is bounded
   by an iteration limit and a token cap.
6. You review the diffs and the test report, approve, and export the result.

Every code revision, test result and decision is kept in an append-only history. It can be
replayed and retried from a checkpoint, and a later edit to it would be detected.

## Research question

Does a three-role team solve more tasks than a single coding agent that gets the same token
budget, or does it only spend more? We answer this on 100 held-out
[MBPP](https://github.com/google-research/google-research/tree/master/mbpp) tasks with hidden
tests. Five systems are compared: a one-shot agent, an iterative agent, the team, the team without
a planner and the team without a tester.

## Team

Group GenAI_DSC120C_04, Deep Learning / Generative AI (DSC120C), University of Europe for Applied
Sciences.

- Wai Yan Tun
- Ivan Logutov
- Artur Yurchenko

## Development setup

Requires [uv](https://docs.astral.sh/uv/) and Docker (Docker Desktop on Windows and macOS).
Generated code runs only in the sandbox image; build it once, and again when it changes:

```bash
docker build --provenance=false --tag devteam-sandbox:3 src/devteam/sandbox/image
```

```bash
uv sync
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run lint-imports
```

CI runs the same checks on every push and pull request
([.github/workflows/ci.yml](.github/workflows/ci.yml)), including the tests marked `docker`. Tests
marked `live` call a paid provider and never run in CI.

Copy `.env.example` to `.env` and add your API key there. Never commit `.env`.

## Running it

Prepare the benchmark data once, in this order (details under
[Data and licenses](#data-and-licenses)):

```bash
uv run devteam data fetch     # download MBPP and MBPP+ into data/raw/
uv run devteam data split     # public records to data/public/, hidden ones to data/hidden/
```

The held-out, dev and extension lists are not part of the setup. The team drew them once and
committed them to `splits/` (backlog B-09); do not draw your own there.

Optional, to repeat the draw as a check: `uv run devteam preflight` (it needs the sandbox image
above), then `uv run devteam data freeze --folder <DIR>` with any empty folder outside the
repository as `<DIR>`. It writes into that folder, not into `splits/`. See
[splits/README.md](splits/README.md).

Start the dashboard and open http://127.0.0.1:8000. It lists the runs; its form starts a
`single-oneshot` run on a task you type in, and each run has a page with the code, where it came
from and whether it loaded in the sandbox.

```bash
uv run devteam serve
```

Run the one-shot agent on one dev task from the command line (a task ID from `splits/dev.txt`):

```bash
uv run devteam run --task <ID>
```

Run the one-shot baseline on the first five dev tasks, score the code on the hidden tests and
print the scores, with one command:

```bash
uv run devteam demo
```

It needs the sandbox image, the benchmark data and an API key, and it makes paid model calls: five
runs with Claude Haiku 5.5, at most USD 0.08 with the default settings. It runs `devteam eval`,
`devteam score` and `devteam report` one after the other. The last lines show how many of the five
runs passed both hidden suites, with tokens and cost.

These commands start runs only with an API key in `.env`; without one, the dashboard still opens
and says why no run can start.

## Documentation

- [docs/proposal.md](docs/proposal.md): problem, users, architecture, methodology, milestones,
  glossary
- [docs/protocol.md](docs/protocol.md): evaluation protocol
- [docs/requirements.md](docs/requirements.md): requirement checklist
- [docs/backlog.md](docs/backlog.md): prioritized work items with acceptance criteria
- [docs/implementation-plan.md](docs/implementation-plan.md): order of work, owners, contracts
  between modules, how changes are made and reviewed
- [PROGRESS.md](PROGRESS.md): weekly progress log

## Data and licenses

The code and documents in this repository are released under the [MIT License](LICENSE).

MBPP is released under CC-BY-4.0 and MBPP+ under Apache-2.0. Neither dataset is stored in this
repository: `uv run devteam data fetch` downloads both at pinned revisions into the gitignored
`data/raw/` folder and checks their SHA-256 checksums. `uv run devteam data split` then writes
what agents may see (task text and function signature) to `data/public/`, and the tests and
reference solutions, each record with a leak marker, to `data/hidden/`. A second split draws new
markers, so it refuses to replace hidden records unless it is run with `--force`; run the leak
audit of every sweep made with the earlier records first. See the license review in the proposal.

After the reference check (`uv run devteam preflight`), the team drew the held-out, dev and
extension lists once with `uv run devteam data freeze` and committed them, task IDs only, to
`splits/` (backlog B-09). Nobody else runs that command without `--folder`; see
[splits/README.md](splits/README.md).

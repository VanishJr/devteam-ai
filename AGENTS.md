# AGENTS.md

Shared context for every AI coding assistant used on this project (Claude Code, Codex, Cursor,
Copilot) and a quick orientation for humans. Keep it short and current.

## Project

DevTeam AI will be a web application in which three LLM agents (planner, coder, tester) turn a
short programming requirement into a verified Python function. Generated code and tests run in a
sandbox, failed tests go back to the coder as change requests, and the loop stops at a fixed
iteration limit and token cap. A human reviews the diff and the test report before anything is
exported.

It is also an experiment: does the three-role team solve more tasks than a single agent under the
same token cap, and at the same actual spend? We measure this on 100 held-out MBPP tasks with
hidden tests.

University team project: Deep Learning / Generative AI (DSC120C), group GenAI_DSC120C_04.

**Status:** v0.1 is released (2026-12-23): the run-time core, the data download and split, the
sandbox, the hidden-test harness, the reference check, the frozen task lists, the scorer, the sweep
runner, a first sweep report, a first dashboard page and the `single-oneshot` variant. Work toward
v0.2 (2026-12-27) follows `docs/backlog.md`. Still missing for the evaluation: the four iterative
variants, the other metrics, the evaluation report and the leak audit.

| Read this | For |
|---|---|
| `docs/requirements.md` | The requirement checklist (IDs F, N, D, E, R) and our interpretations |
| `docs/proposal.md` | Architecture, methodology, milestones, and a glossary of our terms |
| `docs/protocol.md` | The evaluation protocol: variants, budget rules, metrics, decision rule |
| `docs/implementation-plan.md` | **Read before changing anything:** order of work, owners, contracts between modules, how to work on an item and get it reviewed |
| `docs/backlog.md` | Work items with acceptance criteria |
| `PROGRESS.md` | Dated weekly progress log |

## Stack

- Python 3.13, managed with `uv`
- FastAPI + Jinja2 + HTMX: server-rendered dashboard, one process
- Pydantic: validated, immutable handoff types and typed settings
- SQLite: append-only, hash-chained event log plus content-addressed artifacts
- Docker: one disposable container per execution of generated code
- LLM: Claude for official runs, Gemini as a second adapter, both behind our own gateway
- Tooling: pytest, ruff, import-linter

## Layout

```
src/devteam/
  cli.py         the `devteam` command; each subcommand imports only what it needs
  demo.py        `devteam demo`: runs eval, score and report as separate processes
  config.py      typed settings (no path to hidden data)
  export.py      export bundle
  domain/        validated handoffs, input types of the loop's calls, events (pure data)
  llm/           gateway: provider adapters, budget ledger, call log, prices
  agents/        planner, coder, tester, single agent, prompts/
  orchestrator/  engine entry point, state machine, variants, resume / replay / retry
  sandbox/       Docker runner and its image
  storage/       SQLite schema, event log, artifacts, read model for the dashboard
  benchmark/     MBPP fetch, public/hidden split, list freeze, public task access
  scoring/       hidden tests, reference check, scorer, scores database, leak audit
  evaluation/    runner and sweep files (run-time side); metrics and report (scoring side)
  web/           dashboard
tests/           unit/, integration/, journeys/
splits/          frozen task-ID lists (IDs only)
docs/            requirements, proposal, protocol, backlog
data/, var/      local only, gitignored
```

## Commands

```bash
uv sync                      # install
uv run pytest                # tests (never the ones marked `live`)
uv run ruff check .          # lint
uv run ruff format .         # format
uv run lint-imports          # check the import contracts: hidden data, provider SDKs
uv run devteam data fetch    # download MBPP and MBPP+ into data/raw/ (gitignored)
uv run devteam data split    # write public and hidden records into data/public/, data/hidden/
uv run devteam data split --force  # replace an earlier split; audit its sweeps first
uv run devteam preflight     # check every reference solution (Docker, after the split)
uv run devteam data freeze   # draw the task lists into splits/ once (after preflight)
uv run devteam data freeze --folder DIR   # the same draw into an empty folder, to compare
uv run devteam run --task TASK_ID       # one single-oneshot run on a dev task (Docker, paid: OK first)
uv run devteam eval --list dev --variants single-oneshot --repetitions 3   # sweep (paid: OK first)
uv run devteam eval --list dev --limit 5 --variants single-oneshot --repetitions 1   # first 5 tasks (paid)
uv run devteam eval --resume SWEEP_ID    # continue an open sweep from its manifest (paid too)
uv run devteam score --sweep SWEEP_ID    # score a closed sweep on the hidden tests (Docker)
uv run devteam score --run RUN_ID        # one finished run: of a closed sweep, or on a dev task
uv run devteam report --sweep SWEEP_ID   # pass rate, tokens and USD per variant
uv run devteam demo          # eval on five dev tasks, then score and report (Docker, paid: OK first)
uv run pytest -m docker      # only the sandbox tests with real containers (needs Docker)
docker build --provenance=false --tag devteam-sandbox:3 src/devteam/sandbox/image   # build the sandbox image
uv run devteam serve         # dashboard on http://127.0.0.1:8000
```

Commands for running the app, building the sandbox image, fetching data and running sweeps are
added here as they land.

## Rules

1. **Hidden tests stay hidden.** No prompt ever contains MBPP tests, MBPP+ tests, reference
   solutions or a user's held-back acceptance checks. Only `devteam.scoring`,
   `devteam.benchmark.fetch` and `devteam.benchmark.split` touch hidden data. Run-time code
   (`agents`, `orchestrator`, `llm`, `web`, `evaluation.runner`, `evaluation.manifest`, `sandbox`,
   `storage`, `domain`, `config`, `export`, `benchmark.public`) must not import them or
   `devteam.benchmark.freeze`, and must not read scores, that is, import `evaluation.metrics`
   or `evaluation.report`.
   `uv run lint-imports` checks both; the module list is in `pyproject.toml`. As an assistant, do
   not read or copy anything from `data/raw/` or `data/hidden/` into prompts, fixtures, tests,
   docs or chat, and do not tune prompts on tasks in `splits/heldout_100.txt` or
   `splits/extension.txt`.
2. **No secrets in git.** Keys live in `.env`, which is gitignored. Only `.env.example` is
   committed. `docs/course/`, `data/` and `var/` are never committed.
3. **Generated code runs only in the sandbox.** Never `exec`, `eval` or otherwise run
   model-written code on the host, in tests or in tooling.
4. **All LLM calls go through `devteam.llm`.** No provider SDK imports anywhere else. The gateway
   enforces the token cap and logs every call.
5. **History is append-only.** Never update or delete rows in the event log or the artifact
   store. A correction is a new event.
6. **One engine for every variant.** Baselines and ablations are configurations of the same
   engine with the same prompt templates, token cap and sandbox, not separate scripts.
7. **Never weaken a guard.** That means the import contracts, the frozen lists in `splits/`,
   budgets and sandbox limits, and `docs/protocol.md` once it is tagged. If a guard is in your
   way, stop and ask.
8. **No paid or long runs without the human's explicit OK:** tests marked `live`, the pilot,
   sweeps.
9. **`PROGRESS.md` is updated at least once a week** with a dated entry: what was completed, who
   did it, experiments and results, design changes, obstacles and fixes, links to commits and
   issues. Past entries are never rewritten.
10. **Commits:** a conventional tag plus 3 to 4 words, for example `docs: add project proposal`.
    Tags: `feat`, `fix`, `docs`, `test`, `refactor`, `chore`, `ci`. A commit may end with a
    `Co-Authored-By` trailer for an assistant. No "Generated with ..." lines and no links to
    assistant sessions. Requirement and issue IDs go in the pull request, not in the commit
    subject. Pull requests are merged with "Rebase and merge" only. Keep commits small.
    Assistants never commit or push without the human's explicit OK.
11. **Dependencies and tests.** Add packages with `uv add` and commit `uv.lock`. Unit tests use
    the scripted LLM and the fake sandbox: no network, no Docker, no provider calls.
12. **English only** in the repository: code, comments, docs and commit messages.
13. **Keep it explainable.** Any of the three team members must be able to explain any part of the
    system. Prefer simple, explicit code. Give every module a docstring that says what it is
    responsible for. Use the terms of the glossary in `docs/proposal.md`. Update `README.md`,
    `docs/` and this file when behavior, structure or commands change.

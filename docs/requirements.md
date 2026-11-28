# Requirements checklist

A digest of the course requirements for our topic, **DevTeam AI: Planner, Coder and Tester**
(topic 7), so that the team and its AI assistants share one reference without the original PDF.

- **Sources:** the course document "Expanded Product Project Requirements" (topic 7, sections
  1 to 6) and the instructor's project announcement. Both are kept locally in `docs/course/` and
  are not committed, because the document also contains other teams' topics.
- **IDs** are ours. Use them in issues, pull requests and module docstrings.
- **Checkboxes** are ticked when the requirement is demonstrably met, with a link to the evidence.
- The project counts for 40% of the course grade. The instructor expects a complete, working
  product, not a demonstration of a few AI features.

## Functional requirements

| ID | Requirement | Where it lives |
|---|---|---|
| F1 | Task intake: the user submits a small programming specification in a dashboard; input is validated | `web/`, `domain/models.py`, journey 1 |
| F2 | Planner interprets the task, breaks it into steps and plans acceptance criteria | `agents/planner.py` |
| F3 | Coder generates a candidate Python implementation | `agents/coder.py` |
| F4 | Tester generates tests independently of the code-generation prompt, both normal and adversarial | `agents/tester.py` |
| F5 | Code and tests run in a sandbox; failures are inspected | `sandbox/` |
| F6 | Failed tests return as actionable feedback; the coder revises; the loop stops after a bounded number of cycles | `orchestrator/` |
| F7 | Structured planner, coder and tester roles with explicit handoffs and a budgeted iteration loop | `domain/`, `orchestrator/` |
| F8 | The final result is accepted only if independent checks pass; outcomes are compared against independent reference checks | `scoring/`, held-back acceptance checks in the product |
| F9 | Immutable record of code revisions, test results, changes requested by the tester and reasons for accepting the final version | `storage/` |
| F10 | Review and approval gate before export, with diffs and a reproducible test-run report | `web/`, journeys 1 and 2 |
| F11 | Export of the approved code as an artifact | `export.py`, `web/` |
| F12 | Single-agent baseline with the same total token budget, plus an ablation that disables one specialist role | `orchestrator/configs.py`, `llm/budget.py`, protocol section 3 |
| F13 | Saved projects and issue/attempt tracking, with an interface to replay failures and retry a task from a checkpoint | `orchestrator/checkpoints.py`, `web/`, journey 5 |
| F14 | The dashboard shows plan, implementation and test artifacts, the version history, failure feedback and the complete test outcome | `web/` |
| F15 | An integrated, usable application with a clear intended user, recoverable failures and retained state. A static notebook, a fixed demonstration script or a single LLM call does not count | whole system, journey 4 |

- [ ] F1
- [ ] F2
- [ ] F3
- [ ] F4
- [ ] F5
- [ ] F6
- [ ] F7
- [ ] F8
- [ ] F9
- [ ] F10
- [ ] F11
- [ ] F12
- [ ] F13
- [ ] F14
- [ ] F15

## Non-functional requirements

| ID | Requirement | Where it lives |
|---|---|---|
| N1 | All generated code and tests execute in an isolated, disposable sandbox | `sandbox/` |
| N2 | CPU, memory, time, network and file limits are enforced | `sandbox/docker_runner.py` |
| N3 | Generated versions, tests and logs are preserved | `storage/`, `llm/call_log.py` |
| N4 | Reference solutions and hidden tests are never given to the writing agents; independent scoring is separate from agent-generated tests | `benchmark/`, `scoring/`, import contracts, protocol section 9 |
| N5 | Iterations and API spend are limited | `orchestrator/` (iteration limit), `llm/budget.py` (token cap), `evaluation/runner.py` (USD cap) |
| N6 | Code provenance, model configuration and prompt versions are saved | `llm/call_log.py`, `agents/prompts/` |
| N7 | Verbosity and apparent collaboration are not rewarded; actual correctness and regressions determine success | `evaluation/metrics.py` |
| N8 | Reproducible local startup, sample configuration without secrets, automated tests of core components, documented API-cost and compute budget | `README.md`, `.env.example`, `tests/`, proposal |
| N9 | No GPU training is required; affordable APIs, pretrained models or CPU tools are fine | (constraint) |
| N10 | Meaningful technical work beyond calling an API; the team understands its own implementation | (whole project) |

- [ ] N1
- [ ] N2
- [ ] N3
- [ ] N4
- [ ] N5
- [ ] N6
- [ ] N7
- [ ] N8
- [ ] N9
- [ ] N10

## Dataset

| ID | Requirement | Where it lives |
|---|---|---|
| D1 | MBPP: use 100 held-out tasks and additional generated or fault-oriented tests | `benchmark/`, `splits/` |
| D2 | The proposal contains a dataset access and license review | proposal, section 5 |
| D3 | No restricted dataset copies in the repository | `.gitignore`, `benchmark/fetch.py` |

- [ ] D1
- [ ] D2
- [ ] D3

## Evaluation and product acceptance

| ID | Requirement | Where it lives |
|---|---|---|
| E1 | Evaluate at least 75 MBPP tasks with held-out tests on success, valid code, regressions, iteration count and cost. Headline measures: hidden-test pass rate, regression rate, execution cost, collaborative overhead | `evaluation/`, protocol sections 6 and 8 |
| E2 | Compare one-shot single agent, iterative single agent and the three-role team under matched resource budgets | `orchestrator/configs.py`, protocol sections 3, 4 and 6 |
| E3 | Ablate the planner or the tester and report whether collaboration gives a real improvement or merely higher API use | `evaluation/` |
| E4 | Demonstrate task intake, a failing implementation, tester feedback, a corrected patch, a sandbox timeout and an exported artifact | journeys 1 to 3 |
| E5 | The proposal defines five end-to-end user journeys with measurable success criteria. At least five are tested after integration, including a failure/recovery case, with reproducible inputs and expected outcomes | proposal, `tests/journeys/` |
| E6 | At least one meaningful baseline and a genuinely improved pipeline or product design, evaluated on held-out or independently reviewed cases. Report all failures and performance/cost trade-offs; a showcase of hand-picked successes is insufficient | `evaluation/report.py`, proposal section 10 |
| E7 | Usability review with at least three people outside the team: log their difficulties, reproduce critical defects, show at least one improvement or a justified decision not to change | `docs/usability/` (added in v1.0) |
| E8 | Testing, analysis of limitations and failure cases. Live demonstration in the last two weeks of the semester; any member may be asked about architecture, code, methodology or results | final report, presentation |

- [ ] E1
- [ ] E2
- [ ] E3
- [ ] E4
- [ ] E5
- [ ] E6
- [ ] E7
- [ ] E8

## Repository and ongoing development

| ID | Requirement |
|---|---|
| R1 | Create the repository at the start. Commit the proposal first (`docs/proposal.md`): problem statement, intended users, functional and non-functional requirements, dataset access and license review, architecture diagram, baseline, evaluation plan, milestones, risks, each member's responsibilities. The announcement also asks for methodology and technologies |
| R2 | Develop incrementally with meaningful commits and issues or pull requests. Data preparation, baseline, core AI components, interface, tests and evaluation are in the repository as they are developed. A single final upload is not acceptable |
| R3 | Dated `PROGRESS.md`, updated at least weekly: what was completed, which member contributed, experiments and results, design changes, obstacles, fixes, links to commits and issues. No rewriting into a final-week summary |
| R4 | `README.md`, diagrams, installation and test instructions stay current. At completion: final metrics, limitations and a demonstration |
| R5 | Never commit API keys or private data |
| R6 | Tagged releases: v0.1 (feasibility and baseline), v0.2 (integrated end-to-end workflow), v1.0 (tested product and final evidence). Each has a short change log and a reproducible demonstration or test run |
| R7 | A prioritized feature backlog with acceptance criteria, dated issue/PR links and actual individual technical contributions |
| R8 | Final package: concise product README, architecture/data-flow diagram, installation and demo instructions, tests, evaluation report, API cost assumptions, known limitations and next-version roadmap |
| R9 | Suggested sequence: coding tasks and sandbox, then the three-role cycle, then the hidden-test ablation |
| R10 | All three members contribute meaningfully and visibly (commits, pull requests and `PROGRESS.md` entries under their own names) and are available in both presentation weeks |

- [ ] R1
- [ ] R2
- [ ] R3
- [ ] R4
- [ ] R5
- [ ] R6
- [ ] R7
- [ ] R8
- [ ] R9
- [ ] R10

## Our interpretations

The source leaves several points open. This table records how we read them. "Team" means the
choice is ours to make; "Confirm" means we follow this reading until the instructor says
otherwise, and a question below covers it.

| # | Open point | Our reading | Status |
|---|---|---|---|
| 1 | "100 held-out tasks" in one place, "at least 75" in another | We hold out and evaluate 100 tasks | Team |
| 2 | Meaning of "matched budget" | The same cap on total tokens per run (input plus output, thinking included) for every variant. The iteration limit is a safety stop, set high enough that the token cap ends a run that keeps failing. A cap is not a spend, so we also compare pass rates at equal tokens actually spent | Confirm |
| 3 | MBPP task texts often do not name the function that the hidden tests call | Agents receive the function name and parameter names, copied from the `def` line of the reference solution, and nothing else from the hidden side. Fallback if refused: agents get the task text only and the scorer binds the candidate's single top-level function to the expected name | Confirm |
| 4 | "Independent checks" for a user's own task, where no hidden tests exist | Tester-written tests are agent-generated and do not count as independent on their own. The user may supply acceptance checks that are held back from all agents and run only at the acceptance step. Without them, the review page and the export report say "passed agent tests only, not independently verified". Hidden tests exist only for benchmark tasks | Confirm |
| 5 | "Tests independent of the code-generation prompt" | The tester sees the task, the signature and the plan's acceptance criteria, not its implementation steps, and never the implementation or the coder's prompt | Team |
| 6 | "Regression rate", "execution cost", "collaborative overhead" and "valid code" are not defined | We define them in the protocol, section 8 | Confirm |
| 7 | Ablate "planner or tester" | We run both ablations | Team |
| 8 | Kind of sandbox | Docker container per execution | Team |
| 9 | "Saved projects": single user or accounts | One local user, no login | Team |
| 10 | Usability review "where practical" | We treat it as mandatory | Team |
| 11 | Reproducibility with a non-deterministic LLM | Re-running saved code and tests in the sandbox reproduces the result; every LLM call is logged; sweeps are repeated to measure variance | Confirm |
| 12 | AI coding assistants | Allowed | Team |
| 13 | LLM provider | Claude for official runs, Gemini as a second adapter. The requirements name no provider | Confirm |
| 14 | "Additional generated or fault-oriented tests" | The tester's own normal and adversarial tests, plus the published MBPP+ tests as extra hidden tests. Results on the original MBPP tests are also reported separately | Confirm |
| 15 | "Held-out" | Held out from our own prompt development: 100 task IDs sampled with a fixed seed from MBPP's official test range, frozen before any prompt exists | Team |
| 16 | "Issue/attempt tracking" | An issue is one open problem on a task (a change request or a failed run) with a status; attempts are the runs that try to resolve it | Team |

## Questions for the instructor

1. What are the exact presentation dates, and do the proposal or the releases have their own
   deadlines?
2. Is an equal cap on total tokens per run, together with a comparison at equal actual spend, an
   acceptable reading of "matched budget" (point 2)?
3. MBPP task texts often do not name the function the hidden tests call. We plan to copy only the
   function name and parameter names from the reference solution's `def` line and show that to
   the agents. Is that acceptable, or must agents get the task text alone (point 3)?
4. Are our metric definitions acceptable (point 6)?
5. Does the live demonstration run on our own laptop, with Docker and internet access?
6. Is a paid Claude API key acceptable for the official runs, given that a free Gemini key also
   works with the application (point 13)?
7. For a task typed in by a user, with no MBPP hidden tests, what counts as the independent checks
   the result must pass: checks the user supplies and no agent sees, as we plan, or is the tester
   agent's blind test suite plus human approval enough (point 4)?
8. Do the published MBPP+ tests satisfy "additional generated or fault-oriented tests" (point 14)?
9. Is replaying recorded model sessions an acceptable way to give the journey tests "reproducible
   inputs and expected outcomes" (point 11)?

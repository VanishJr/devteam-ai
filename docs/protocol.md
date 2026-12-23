# Evaluation protocol

**Status: draft (2026-11-28).** This file is frozen and tagged `protocol-v1` before the first
model call on a held-out task, planned for the end of v0.2. After the tag it changes only by the
rerun rule in section 10. Values marked *provisional* are set on the dev set by the rules in
section 5 and are final at the tag.

The proposal ([proposal.md](proposal.md), section 10) summarises this file. Where the two differ,
this file wins. Terms such as run, revision, repetition and sweep are defined in the proposal's
glossary (section 17).

## 1. Question

Does a team of planner, coder and tester solve more tasks than a single agent that iterates on its
own code, when both work under the same token cap? If it does, is it still ahead when both have
spent the same number of tokens?

## 2. Tasks

| Set | Size | Drawn from | Used for |
|---|---|---|---|
| Held-out | 100 | Eligible MBPP+ tasks in MBPP's official test range (IDs 11 to 510) | The primary result |
| Dev | 30 | Eligible MBPP+ tasks in MBPP's train and validation ranges (IDs 511 to 974) | Prompt development, pilot, dress rehearsal |
| Extension | All remaining eligible tasks, at most 241 | Both ranges | A secondary analysis with more tasks (section 11) |

- **Pool:** the 378 MBPP+ tasks at a pinned revision. All of them are also in MBPP-sanitized. Of
  the 378, 224 lie in the test range, 147 in the train and validation ranges, and 7 are MBPP's
  few-shot examples (IDs 1 to 10), which we do not use.
- **Eligible** means that the function signature could be extracted, that the MBPP+ reference
  solution passes both hidden suites in our own sandbox in 3 of 3 runs, each within one third of
  the scoring time limit, and that a function that only returns `None` fails both suites. If such
  a function passes a suite, the suite cannot tell right from wrong code; tasks 737, 787 and 794
  are excluded for this reason. This check runs before sampling, so no task is excluded after
  results are seen.
- **Sampling:** once, with a fixed seed. The three ID lists are committed together, before any
  prompt exists. The freeze command refuses to overwrite them and CI checks their hashes.
- **What agents see:** the task text, the function name and the parameter names with their default
  values. Nothing else from the dataset. The signature comes from the `def` line of the MBPP+
  reference solution; type annotations and docstrings are dropped.
- **Hidden suites:** the original MBPP asserts (3 to 7 per task) and the MBPP+ tests.

## 3. Variants

All variants are configurations of one engine. They use the same model, effort level, token cap,
iteration limit, sandbox limits and gateway.

| Variant | Plan call | Who writes the tests | Role in the study |
|---|---|---|---|
| `single-oneshot` | No | Nobody: one call, no tests, no loop | Floor |
| `single-iter` | No | The agent that wrote the code, with the code in view | Main opponent |
| `team-notester` | Yes | The coder, with the code in view | Ablation: no tester role |
| `team-noplanner` | No | A tester that cannot see the code | Ablation: no planner role |
| `team` | Yes | A tester that cannot see the code | The system under test |

`team-notester` does not remove testing. It removes the tester's independence. The four iterative
variants form a two-by-two design: plan call yes or no, tests written blind or with the code in
view.

**Call sequence.** The four iterative variants make the same sequence of calls from the same five
prompt templates. They differ only in the two switches of the table.

1. `plan` (only with a plan call): steps for the coder, acceptance criteria for the test author.
2. `code`: revision 1.
3. `tests`: one suite of normal and adversarial tests, written once per run.
4. The sandbox executes the suite against the latest revision. No model call.
5. `change request` (only if a test failed): written by the test author from the execution report.
6. `revise`: the next revision. Back to step 4.

**What each call can see.**

| Call | Blind tester (`team`, `team-noplanner`) | Code in view (`single-iter`, `team-notester`) |
|---|---|---|
| `tests` | Task, signature, acceptance criteria of the plan if there is one | The same, plus the plan steps and the code |
| `change request` | Task, acceptance criteria, its own tests, the execution report | Everything produced so far |
| `code`, `revise` | Task, signature, plan if there is one, change requests, execution reports | The same, plus the tests |

**Rules that hold for every variant.**

- Every call is a fresh prompt built from stored artifacts. No variant carries a growing
  conversation.
- The wording of a template is identical across variants, including the test-writing instructions.
- Agents are never told how much budget is left.
- No call ever sees hidden tests, reference solutions or scores.
- A test changes only through the dispute step below.

**Disputed tests.** The code author may flag a test as wrong, with a reason. The test author is
then asked again for the expected value from the task and the acceptance criteria only, without
the reason and without any code. The test changes only if this fresh answer differs from the
original. A test can be disputed once. The step is paid from the run's budget and does not use an
iteration. In code-in-view variants the same restricted prompt is used.

## 4. Budget rules

| Rule | Value |
|---|---|
| Token cap per run | 30,000 total tokens (provisional): input plus output, thinking included |
| Iteration limit | 10 revisions per run (provisional). A safety stop; the token cap is the real limit |
| Effort level | One value for every call, logged with each call (provisional: `medium`) |
| Model | `claude-haiku-5-5` for every role and variant |

- **Hard cap by construction.** Before a call, the gateway counts the input tokens and sets the
  response limit to what is left of the budget. If less than 2,000 tokens would remain for the
  response, the call is refused and the run ends as `budget_exhausted`. A response cut off by the
  limit is counted, ends the run the same way, and the last complete revision is final.
- **Malformed output.** A handoff that fails validation gets one repair call, which is counted.
  A second failure ends the run as `failed`. A refusal by the model is not a handoff: it gets no
  repair call, ends the run as `failed` at once, and its text never becomes a revision. The
  malformed rate is reported per role, with refusals counted separately by the stop reason in the
  call log.
- **Retries.** The provider SDK's own retries are switched off. The gateway retries rate-limit and
  server errors itself, so every attempt is in the call log.
- **Benchmark mode** forbids prompt caching, fallback models and per-role models. The model id
  returned with each response is stored, and a sweep must contain exactly one.
- **Resume.** The ledger of a resumed run is rebuilt from the call log, so a resumed run gets no
  extra budget.
- **Reuse.** A stored response is reused only for the same sweep, task, variant, repetition,
  start number and step number. Two repetitions with identical prompts make two provider calls.
  The start number tells a voided run from the run that replaces it (section 10).

## 5. Calibration on the dev set

All of this happens before the tag, and only on dev tasks.

1. **Pilot (v0.1).** `single-oneshot` on the 30 dev tasks, three repetitions, on Claude Haiku 5.5
   and Claude Sonnet 5.5 at the pinned effort level and a reduced cap of 10,000 tokens per run.
   Haiku 5.5 is the benchmark model because the full protocol on Sonnet 5.5 does not fit our
   budget. The pilot does not choose the model; it measures how much room for improvement is left.
   - If one-shot solves more than 90% of the dev tasks, we run the study anyway, report the
     ceiling as a limitation, and leave the primary analysis unchanged.
   - Every one-shot failure is labelled "format not fixed by the task text" or "logic", and the
     share of each is reported. If the first kind exceeds 10% of the dev tasks, the team decides
     before the tag whether every variant gets the first original assert of each task as a public
     example. That assert would then leave the hidden set. The decision and its reason are
     recorded in `PROGRESS.md`.
2. **Dress rehearsal (v0.2).** All five variants on the dev set, three repetitions, through the
   whole pipeline: generation, scoring, leak audit and the analysis script.
   - **Token cap:** the 90th percentile of total tokens used by `team` runs that ended with all
     their own tests passing, rounded up to the next 5,000.
   - **Iteration limit:** the smallest value at which at most 5% of failing runs stop at the
     iteration limit instead of the token cap.
   - **Dispute step:** kept only if it changed or removed more invalid tests than valid ones. A
     test is invalid if the reference solution fails it. Otherwise the step is switched off for
     every variant.
3. **Equal tuning.** Each variant gets the same number of prompt-tuning rounds. Prompt versions
   and dev results per variant are recorded in a tuning log in the repository.

## 6. Primary result and decision rule

- **A run is solved** if its final revision passes every hidden test of both suites. A run with no
  parsable revision, a cut-off final call or a hidden-test timeout is not solved.
- **Task score:** the mean of "solved" over the three repetitions of a task.
- **Variant score:** the mean task score over the 100 held-out tasks.
- **Primary comparison:** `team` minus `single-iter`.

The verdict follows from the 95% confidence interval of that difference.

| Interval | Verdict |
|---|---|
| Entirely above 0 | The team is better. We state how many times more tokens it used and the equal-spend result below |
| Entirely below 0 | The team is worse |
| Entirely within ±5 percentage points | The two are equivalent. If the team used more tokens, the answer is "merely higher API use" |
| Anything else | Inconclusive. We report the largest difference the interval rules out |

**Equal spend.** The same cap does not mean the same spend: a single agent often stops early. So
we also report pass rate against tokens actually spent. This needs no extra model calls, because
every revision is scored and the ledger records the running token count when each revision is
saved.

- Pass rate at budget *b*: the share of runs whose latest revision saved within *b* tokens is
  solved.
- Reported for the four iterative variants at one sixth, one third, two thirds and all of the cap
  (5,000, 10,000, 20,000 and 30,000 tokens at the provisional cap).
- We say the team is better at equal spend only at budgets where the interval of the difference
  excludes zero. A higher pass rate bought with more tokens is reported as exactly that.
- `single-oneshot` cannot use the budget. It is reported at its actual spend as a floor.

## 7. Statistics

- **Unit:** the task. Repetitions of a task are averaged first, never pooled as if independent.
- **Intervals:** paired bootstrap over tasks, 10,000 resamples, the same resampled tasks for both
  variants.
- **Cross-check:** a paired sign-flip permutation test on the per-task differences. McNemar's test
  per repetition is shown for description only.
- **Secondary comparisons,** with Holm correction: `team` minus `team-noplanner`, and `team` minus
  `team-notester`. The two-by-two table of planner effect and tester effect is descriptive.
- **Smallest difference we care about:** 5 percentage points.
- **What 100 tasks can show:** our estimate is that a true difference of about 8 to 10 points will
  usually be detected and a 5-point difference usually will not. We recompute this from the
  variance seen in the dress rehearsal and state it in the report.

## 8. Metrics

The denominator is always the runs listed in the sweep manifest.

| Metric | Definition |
|---|---|
| Hidden-test pass rate | Section 6. Also reported per suite: original asserts, MBPP+ |
| Valid-code rate | Share of runs whose final revision parses, loads in the sandbox, and defines a function with the expected name that accepts the number of arguments the hidden tests pass |
| Regression rate | Revision level: share of revisions after the first that fail a hidden suite the previous revision passed, with counts. Task level: share of runs where an earlier revision was solved and the final one is not |
| Iterations | Revisions per run, and the share of runs solved by revision *k* |
| Cost | Input and output tokens and USD per run. Cost per solved task: total spend of a variant divided by its solved runs, failures included |
| Collaborative overhead | Share of a variant's tokens spent in `plan`, `tests`, `change request` and dispute calls. Also the ratio of total tokens, `team` to `single-iter`, over all tasks |
| Execution cost | Sandbox executions and wall-clock seconds per run |
| Agent-test validity | Share of agent-written tests that the reference solution passes, for every test-writing variant |
| False accepts and rejects | Runs that ended with all agent tests passing but are not solved, and runs that ended failed but are solved |
| Gain and loss | Final pass rate split into: solved at revision 1, fixed later, broken later |
| Stop reasons | Per variant: tests passed, iteration limit, token cap, malformed output, refusal |
| Disputes | Tests changed or removed per variant, and how many of those the reference solution passes |
| Memorisation | Section 9 |

All of these except cost and stop reasons are computed on the scoring side.

## 9. Keeping hidden data hidden

- **Separate stores.** The split writes public and hidden records to different folders. Run-time
  code has no setting for the hidden folder.
- **Import contracts**, checked in CI: run-time packages may not import the scoring package or the
  score readers.
- **Separate processes and order.** Scoring is its own command. It refuses a sweep that is not
  closed, and closing a sweep records the head hash of its event log. All held-out generation
  finishes before any held-out scoring starts.
- **Separate database.** Scores are in their own file. It stores test numbers and outcomes, never
  test text or assertion messages.
- **Leak audit** after every sweep, over the full call log:
  - Every hidden record carries a unique random marker line. A marker anywhere in a request is a
    leak.
  - The gateway tags each part of a request by origin: our template, a public task field, model
    output, sandbox output. A hidden test line or reference line of 20 or more characters, other
    than the signature line, found in a template or task part is a leak.
  - A leak invalidates the sweep.
  - The same match inside model or sandbox output is not a leak. The model has probably seen MBPP
    in training and may reproduce it. We report these matches per variant as the memorisation
    rate.

## 10. Running the official sweep

- **Frozen at the tag:** templates, model, effort level, caps, limits, the analysis script and
  this file.
- **Manifest.** Before the sweep starts, the list of official runs (task, variant, repetition) is
  written. Only these count. Retries and replays started by hand are excluded by the metrics code.
- **Order.** Variants are interleaved within each task and repetition, in a seeded random order.
- **No human gate.** A benchmark run cannot take the "human requests changes" step.
- **Infrastructure failures** are a provider outage that outlasts the gateway's retries, a Docker
  daemon failure and a host crash. Such a run is voided and started again once, with the next
  start number: the new run reuses no response of the voided run and its budget begins at zero.
  An entry of the manifest gets a new start number only once, and never after one of its runs
  has reached a final event. If an infrastructure failure hits the new run too, that run is not
  voided: it keeps its start number and is resumed after every such failure, with no extra
  budget (section 4), until it reaches a final event. Voided runs stay in the log and are
  counted per variant. Everything else is a result: malformed output, a timeout of generated
  code, an exhausted budget, a refusal.
- **Which run counts.** The first start of an entry of the manifest (task, variant, repetition)
  has start number 1; the log stores a start number only from the second start on. For each
  entry, the highest start number is taken over all runs of the entry, with or without a final
  event, and only a run with that start number and a final event counts. So once an entry is
  started again with the next start number, no run with a lower start number counts, even if it
  has a final event against the rule above or reaches one later. The sweep cannot be closed
  until every entry has a run that counts.
- **Scoring** runs on one machine, one execution at a time, twice. The two passes are compared and
  every difference is reported.
- **Rerun rule.** After the tag, prompts and configuration never change. A harness bug that
  affects all variants alike may be fixed. Then all five variants are rerun, and the superseded
  results are kept in an appendix of the report. The budget covers one full rerun.
- **Money.** A dedicated API key is used, and the ledger total is compared with the provider's
  usage report.

## 11. Extension set

After the official sweep, the same frozen protocol is run on the extension set if at least USD 60
of the budget is left and there is time before the presentation, whatever the primary result was.
It is reported as a secondary analysis, separately and pooled with the held-out set. The 100
held-out tasks remain the primary result.

## 12. Limits of what the result can claim

- **Contamination.** MBPP is public and probably in the training data. It helps the one-shot agent
  most, and a tester may reproduce the original asserts from memory. So the combined suite is
  primary and the memorisation rate is reported.
- **Built-in thinking.** The model already plans inside each call. The result holds for this
  model and effort level.
- **Same model in every role.** The tester is blind to the code, but it shares the coder's blind
  spots. Its tests are blind, not statistically independent.
- **Shared plan.** A planner mistake reaches both coder and tester.
- **Task size.** Single short functions leave little for planning to add. We claim nothing beyond
  them.
- **One prompt set.** A different wording could change the result.
- **Signature-only prompts.** Published MBPP results show the asserts in the prompt. Ours do not,
  so the numbers are not comparable.
- **Ceiling.** If one-shot already solves most tasks, differences between variants shrink.

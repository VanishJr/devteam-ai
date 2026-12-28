# Progress log

Dated entries, newest first, at least one per week. Past entries are never rewritten; a correction
goes into a new entry.

## Entry template

```markdown
## YYYY-MM-DD: short title

**Members:** who worked on what
**Completed:**
**Experiments and results:**
**Design changes:**
**Obstacles and fixes:**
**Links:** commits, issues, pull requests
**Next:**
```

---

## 2026-12-28: New dates for v0.2 and v1.0

**Members:** Ivan Logutov moved the dates.

**Completed:** nothing new since the release of v0.1.

**Experiments and results:** none.

**Design changes:**
- v0.2 moves from 2026-12-27 to 2027-01-10 and v1.0 from 2027-01-03 to 2027-01-17, two weeks each.
  The week from January 18 to 24 is the buffer. The content of both releases stays the same.
- The presentation dates are still not announced. The plan no longer assumes early January: if the
  presentations come before January 17, we show the latest release.

**Obstacles and fixes:**
- v0.2 was due on 2026-12-27 and was not released. All its items (B-22 to B-33) are still open. v0.1
  came out only four days before that date, and the holidays followed. v1.0 depends on v0.2, so it
  moves with it.

**Links:** milestones v0.2 and v1.0; issue #22; #104 (this entry).

**Next:** the loop engine (B-22), the leak audit (B-29), a backlog item for the public example, and
the acceptance criteria of the other v0.2 items.

## 2026-12-23: Release v0.1

**Members:** Ivan Logutov wrote `devteam demo` and prepared the release (B-21, taken over from Wai
Yan Tun on 2026-12-23). Wai Yan had written the change log and the README part (#92, with
corrections by Ivan). Artur Yurchenko reviewed #92 and #99 to #102.

**Completed:**
- v0.1, feasibility and baseline: version `0.1.0`, tag `v0.1`, a GitHub release and the change log.
  It has the one-shot baseline from the benchmark data to the scores. What it contains is in
  `CHANGELOG.md`.
- `uv run devteam demo` runs `single-oneshot` on the first five dev tasks, scores the code on the
  hidden tests and prints the scores (#101). This is the reproducible demonstration of v0.1.

**Experiments and results:**
- One real run of `devteam demo` on the branch of #101, before its merge, with Claude Haiku 5.5,
  effort `medium`, the default token cap of 30,000 and templates `v1`: sweep
  `sweep-20261223T205407Z-2bf4ade4`, 5 tasks, 1 repetition. 4 of 5 runs passed both hidden suites;
  2,019 input and 376 output tokens, USD 0.0004. Head of the event log: seq 748,
  `0262226f8c9880ea327fcc5c4d210f058d2622149cbc23bbf9fe326f694cfdb7`. Five tasks show that the
  pipeline works; the measured baseline is the pilot (entry below).

**Design changes:**
- `devteam demo` starts `eval`, `score` and `report` as three processes, because a process that runs
  agents may never load scoring code.
- `devteam eval --limit N` takes the first N tasks of the dev list. The official lists take no
  limit, so an official sweep always runs its whole list.

**Obstacles and fixes:**
- The release came after its date of 2026-12-22 (entry below).
- Guarded paths need two reviews, but several changes to them have fewer on GitHub. Two are still to
  be looked at. #100 (`docs/protocol.md`) had one approval, by Artur; Wai Yan looks at it before the
  `protocol-v1` tag. #90 (the scorer) had none; Artur or Wai Yan looks at Ivan's commits in it
  before the official sweep is scored.

**Links:** issue #21; #92, #101 and #103 (this entry); [release
v0.1](https://github.com/VanishJr/devteam-ai/releases/tag/v0.1).

**Next:** v0.2: the loop engine and the four iterative variants (B-22), their prompts (B-23), the
leak audit (B-29) and the public example that the team decided on. The other v0.2 items still need
their full acceptance criteria in `docs/backlog.md`.

## 2026-12-23: One-shot pilot on the dev set

**Members:** Ivan Logutov approved and ran the pilot and scored it (B-19). Ivan, Artur Yurchenko
and Wai Yan Tun took the decision on public examples below.

**Completed:**
- `single-oneshot` ran on the 30 tasks of `splits/dev.txt`, three repetitions, once with Claude
  Haiku 5.5 and once with Claude Sonnet 5.5: two sweeps of 90 runs each. Both are closed and
  scored on both hidden suites.
- Before the sweeps, one run of dev task 554 with Sonnet 5.5 checked that the adapter works with
  that model: run `02f15160848441a99e7dc86b26f0cb3e`, 398 input and 37 output tokens.
- Every failed run is labelled "format not fixed by the task text" or "logic". "Format" also
  covers a task text that allows several readings, when the code follows one and the tests expect
  another. The labels are preliminary: they were assigned once and no team member has checked
  them.

**Experiments and results:**
- Setup of both sweeps: the code of #99 (head `9f67ff5`, the same tree as `85271bd` on `main`),
  templates `v1`, effort `medium`, a token cap of 10,000 per run (protocol, section 5), 4 runs at
  a time, sandbox image `devteam-sandbox:3@sha256:552a2a9f…`. The model and the cap were set for
  the command only; `.env` and the defaults were not changed.

  | | Haiku 5.5 | Sonnet 5.5 |
  |---|---|---|
  | Sweep | `sweep-20261223T192702Z-f7dffc8b` | `sweep-20261223T192838Z-e9c18b78` |
  | Seed | 2841747707 | 2208523046 |
  | Head of the event log | seq 368, `a88cb6116a591ce541932f205d7e35918ec30a762d6fd737fab110d1a8323db7` | seq 728, `5b4d77e6287367bf069f769223e4a13052f74d7dd0735d170519dc142e0360bc` |
  | Scoring pass | 1 | 2 |
  | Passed MBPP asserts | 77 of 90 (85.6%) | 84 of 90 (93.3%) |
  | Passed MBPP+ | 71 of 90 (78.9%) | 78 of 90 (86.7%) |
  | Passed both (solved) | 64 of 90 (71.1%) | 75 of 90 (83.3%) |
  | Tasks solved in all three repetitions | 19 of 30 | 25 of 30 |
  | Tasks solved in none | 5 of 30 | 5 of 30 |
  | Input / output tokens | 36,786 / 9,890 | 36,786 / 6,277 |
  | Tokens per run: mean, largest | 519, 964 | 478, 598 |
  | Cost of the sweep | USD 0.0086 | USD 0.1363 |
  | Cost per run | USD 0.0001 | USD 0.0015 |

- The pilot cost USD 0.15 in all, with the check run, by the price table in
  `devteam.llm.pricing`. The cost guard had bounded the two sweeps at USD 0.45 and USD 9.
- Pass rates, tokens and cost per sweep come from `devteam report`. The rates per suite come from
  the scores database (`suite_scores` of each pass; each run has one revision).
- Each of the 180 runs made one code call with `prompt_version = v1`, and every call ended
  normally: no repair call, no refusal, no stop at the output limit, no retry. Every revision
  loaded in the sandbox.
- Both models are below the 90% line of protocol section 5. But the room that a loop can use is
  smaller than the pass rates suggest: 14 of the 26 failures of Haiku and all 15 of Sonnet are in
  five tasks whose tests expect something other than the natural reading (see below), and only 2
  failures are logic errors.
- 41 runs failed, on 11 tasks:

  | | Failed runs | Format | Logic | Dev tasks with a format failure |
  |---|---|---|---|---|
  | Haiku 5.5 | 26 | 24 | 2 | 10 of 30: 558, 573, 579, 593, 612, 615, 722, 759, 769, 771 |
  | Sonnet 5.5 | 15 | 15 | 0 | 5 of 30: 558, 593, 612, 615, 771 |
  | Both | 41 | 39 (95%) | 2 (5%) | |

  The two logic failures are Haiku runs of task 589. With both models the format failures exceed
  10% of the dev tasks, so the team takes the decision of protocol section 5 (below).
- The format failures concern the order of the result, the exact form of a number, which of two
  readings of a word was meant, whether a boundary counts, and conventions for inputs the text
  does not mention. In five tasks (558, 593, 612, 615 and 771) the tests expect something other
  than the most natural reading of the text. The first original assert as a public example would
  show the expected form in 4 of the 10 Haiku tasks (573, 615, 722, 769) and in 1 of the 5 Sonnet
  tasks (615). Format failures would stay possible in 6 and 4 of the 30 tasks, still more than 10%.
  They remain a limitation of the benchmark, reported with the results.
- The labels of these five tasks are the least certain. Without them, format failures remain in 5 of
  30 tasks for Haiku, still above the 10%, and in none for Sonnet.
- The longest run used 964 tokens, a tenth of the pilot's cap. This says little about the loop
  variants, so the token cap and the iteration limit stay provisional until the dress rehearsal
  (B-31).

**Design changes:**
- Decision of the team, 2026-12-23 (protocol, section 5): every variant gets the first original
  assert of each task as a public example, and the assert leaves the hidden set. It is the same for
  every variant, and it should remove part of the failures where the task text does not settle the
  expected form.
- Nothing of this is built yet, and nothing changes for the agents until it is. It is planned for
  v0.2, before the first tuning round (B-23) and the dress rehearsal (B-31), and needs, in this
  order:
  1. The leak audit (B-29) of every sweep made with the current hidden records. A new split
     replaces the leak markers, and no sweep has been audited yet.
  2. The rules that forbid it today: protocol sections 2 and 12, proposal sections 5 and 16, rule 1
     of `AGENTS.md`, `docs/requirements.md`, the contract of `PublicTask` in the implementation
     plan (section 4.3), `README.md` and the README of the prompts.
  3. A split that moves the assert from the hidden to the public record. Two guards change for this
     on purpose: the self-check of the split and `PublicTask`.
  4. The reference check again, on the shorter hidden suite. The task lists stay as they are; a
     listed task that is no longer eligible would need a decision of the team.
  5. The one-shot baseline again on the dev set (a paid run).
- To check when it is built: whether the MBPP+ tests of a task repeat the assert that becomes
  public. Then it would not leave the hidden set completely.
- The protocol now has the `None` rule in the definition of "eligible" and says how a refusal by the
  model is handled (#100). Both rules were already in use; the edits were written after the pilot,
  which had no refusal.

**Obstacles and fixes:**
- v0.1 was due on 2026-12-22 and was not released. Still open at the end of that day: B-09, B-16 to
  B-19, B-21 and the last criterion of B-01. The new date is 2026-12-23. The dates of v0.2 and v1.0
  have not changed, so four days are left for v0.2.

**Links:** issue #19; #99 (the templates the pilot used); #100 (protocol); #102 (this entry).

**Next:**
- The release (B-21): version `0.1.0`, tag `v0.1` and the GitHub release. The demo command is merged
  (#101).
- v0.2: a backlog item for the public example, with an owner. Before the `protocol-v1` tag, define
  the malformed rate exactly (per call or per run).

## 2026-12-23: First prompt templates

**Members:** Ivan Logutov wrote the templates, the tuning log and their test, updated the docs
and made the one paid run (B-16).

**Completed:**
- `src/devteam/agents/prompts/` holds the first templates, version `v1`: `code.txt` for the code
  call and `repair.txt` for the one repair call. With them `devteam run --task ID` and the
  dashboard can start a `single-oneshot` run.
- The tuning log `src/devteam/agents/prompts/TUNING.md` records `v1` as round 0.
- `tests/unit/test_prompt_files.py` checks the templates of the repository: they load, their
  version has an entry in the tuning log, `code` and `repair` use every placeholder they have,
  the prompt has no gap and no heading without content when the signature, the examples and the
  earlier answer are empty, and no template contains `assert`.
- The docs and messages that said the templates do not exist yet are updated. A missing `VERSION`
  file is now reported as missing, like a missing template file.

**Experiments and results:**
- No model was called while the templates were written. They are based on the text and signature
  of dev tasks 554, 558, 564 and 566 only.
- One paid run as evidence for the first criterion of B-16, on 2026-12-23: `devteam run --task
  554`, the first task of `splits/dev.txt`. Run `d3edbcc6e22746abb08c74434630c399`, Claude Haiku
  5.5 (`claude-haiku-5-5`), effort `medium`, token cap 30,000. One code call with
  `prompt_version = v1` and no repair call: 398 input and 35 output tokens, 433 in total, about
  0.00006 USD by the price table in `devteam.llm.pricing`. The run wrote one revision, the code
  loaded in the sandbox (`devteam-sandbox:3@sha256:552a2a9f…`), and the run ended as
  `ready_for_review`. The run page of the dashboard shows the revision, the model, the prompt
  version and the tokens. The run was not scored, and the templates were not changed after it.

**Design changes:**
- `code.txt` says nothing about roles, the loop, attempts or the budget, so that all five variants
  can share it (B-22).
- The task comes last, after a line that names the parts that follow if there are any. The loader
  keeps the template text around an empty value, so a heading of its own for the signature or the
  examples would stand alone whenever the value is empty. The examples are empty for every
  benchmark task.
- `repair.txt` repeats the rules of `code.txt`, shows the earlier answer and the problems, and asks
  for the answer again. It says nothing about the logic of the code, since `single-oneshot` has no
  feedback.
- No tuning round: the loop's templates do not exist yet, and every variant must get the same
  number of rounds.

**Obstacles and fixes:** none.

**Links:** issue #16; #77 and #86 (engine, `devteam run`, agent and loader); #99 (the templates
and this entry).

**Next:** the pilot on the dev set (B-19). Before the `protocol-v1` tag, a separate pull request
for the "Malformed output" bullet in `docs/protocol.md`, section 4 (refusals).

## 2026-12-23: Frozen task lists

**Members:** Ivan Logutov wrote the freeze command, drew the lists and tightened the tests (B-09,
taken over from Artur Yurchenko on 2026-12-21, because the result of the reference check exists
only on Ivan's computer). Artur reviewed the lists (#93).

**Completed:**
- `devteam data freeze` (#85) draws the held-out, dev and extension lists from the eligible task
  IDs of the reference check, with a fixed seed. It refuses to overwrite existing lists.
- The lists are on `main` (#93), in one commit that holds only the three lists and
  `splits/SHA256SUMS`: `d96589d782260407b842b8cedf9d9790d3593d6b`, `chore: add frozen task lists`.
  At that commit `src/devteam/agents/prompts/` holds only its README, so no prompt template was in
  the repository when the lists were fixed.
- CI compares the lists with their recorded hashes since #93, which was the last open criterion of
  B-01. #97 closes two gaps in that check: deleting all four files, and changing a list together
  with its hash, now fail too.

**Experiments and results:**
- The draw ran once, on 2026-12-21, on the reference check result of 2026-12-18 (pool 378,
  eligible 373). No model call.

  | List | IDs | SHA-256 |
  |---|---|---|
  | `heldout_100.txt` | 100, drawn from IDs 11 to 510 | `5344eabdc713dc3e55465e71cf7b608744d4f8b6c3b86d93fe58cae75c11f473` |
  | `dev.txt` | 30, drawn from IDs 511 to 974 | `cc54be746b115fdc75e9a099a9a2520030c889a2e53805e27fdc15699d009be7` |
  | `extension.txt` | 236, all other eligible IDs except 1 to 10 | `6a77dbf4e13f51525e276203cc98602c2d28f451f50a6bca9890e134d3ff7f35` |

- Drawing again into a temporary folder on 2026-12-23, at the commit above, gave four identical
  files.
- Tasks 737, 787 and 794 were left open in the entry of 2026-12-18. Before the draw, Ivan checked
  the structure of their MBPP+ scripts without running them. Each script has 15 lines, no assert
  and no function with an assert. It calls the task function in a loop and compares the result
  with nothing. The scripts of three ordinary tasks, for comparison, have 28 lines and a function
  with two asserts, called in a loop. So the three scripts do not check the result, our harness is
  not at fault, and the three tasks stay excluded.
- On 2026-12-23 `devteam preflight --tasks 737 787 794` was run at the commit above, on the image
  `devteam-sandbox:3@sha256:10be728b…`. Each task got the same reason code as on 2026-12-18,
  `none_passes_plus`. With `--tasks` the command writes nothing, so the saved result is unchanged.

**Design changes:**
- The draw ranks the eligible IDs by the SHA-256 of `<seed>:<task ID>` and takes the lowest. It
  uses no random number generator, so the lists do not depend on the operating system or the
  Python version, and anyone can repeat the draw from the three lists alone (`splits/README.md`).
  The seed was fixed in #85, before the draw.

**Obstacles and fixes:**
- The branch of the reference check did not contain one fix of the sandbox yet (d92b62f, #81,
  written on 2026-12-17 and merged on 2026-12-21): a container that ends with exit code 137 now
  counts as out of memory, also without Docker's own mark. No other code in `scoring/` or
  `sandbox/` changed between the check and the draw. The fix could change a verdict of the check
  only if a container was killed after its last test had finished. The full check was not
  repeated; the run on tasks 737, 787 and 794 above contains the fix.
- The image that the check recorded (`devteam-sandbox:3@sha256:005d326a…`) no longer exists on
  Ivan's computer, because the Docker tests rebuild the same tag. #96 (open) gives the tests a tag
  of their own.

**Links:** pull requests #85, #93 and #97, issues #9 (B-09) and #1 (B-01).

**Next:**
- B-16: write the prompt templates, on dev tasks only.
- Add the `None` rule to the definition of "eligible" in protocol section 2 and proposal section 5
  before the protocol is tagged. The held-out list does not depend on it; the dev list does.

## 2026-12-22: Start number rules in the protocol

**Members:** Ivan Logutov wrote the rules and the pull request (#95). Wai Yan Tun commented on it
in review; the rule against a new start after a result, the B-18 criterion for it and the
sentence on start number 1 come from his comments.

**Completed:**
- `docs/protocol.md`, section 10, says which run of a manifest entry counts, what happens when
  the second start is hit by an infrastructure failure too, and that a result is never replaced
  by a new start (#95). The protocol is still a draft; no tag exists.
- B-18 has three more acceptance criteria for these rules. One older criterion of B-18 and the
  "Done when" of B-34 are reworded to match. Issues #18 and #34 carry the same text.
- The module docstrings of `orchestrator/engine.py` and `evaluation/runner.py` give the counting
  rule and the closing condition in the words of the protocol. The one of `llm/gateway.py` now
  points to section 10 instead of saying that such a run is voided. No code changed.

**Experiments and results:** none. No model call was made.

**Design changes:**
- The start number came with #91 and tells a voided run from the run that replaces it. The
  first start of an entry has start number 1, and the log stores a start number only from the
  second start on. The protocol now says so itself.
- **Which run counts.** For an entry of the manifest (task, variant, repetition), the highest
  start number is taken over all runs of the entry, with or without a final event. Only a run
  with that start number and a final event counts, and a sweep cannot be closed until every
  entry has a run that counts. Before, the protocol did not say this, and the engine docstring
  ("the run with a final event and the highest start number") could be read differently in one
  case: start 1 is final, and start 2 was started and interrupted. The scorer of #90 (open)
  already refuses a closing record that counts start 1 there, so the sweep runner (B-18) has to
  follow the same rule.
- **A second infrastructure failure.** An entry gets a new start number only once. If an
  infrastructure failure hits the second start too, that run is not voided: it keeps its start
  number and is resumed after every such failure, with no extra budget, until it reaches a final
  event. We chose resuming over a third start because spend stays bounded: at most two budgets
  per entry, and no loop of fresh starts during a long outage. The entry still gets a result, so
  the sweep can be closed, and the rule depends only on the kind of failure, never on the result
  of a run.
- **No new start after a result.** An entry never gets a new start number after one of its runs
  has reached a final event. Without this sentence the counting rule would have let a later
  start replace a finished run, so a result could have been re-rolled. The case "start 1 final,
  start 2 interrupted" can now arise only when this rule is broken or by a race, and the
  counting rule says that the earlier run does not count even then.

**Obstacles and fixes:**
- The start rules are kept by the sweep runner, which is not written yet, and nothing in the
  code enforces them today. The engine accepts any start number from 2 for any entry, and the
  scorer of #90 checks "highest start number and a final event", not the order of events. So a
  start by hand after a final event is forbidden but not refused. It is visible in the
  append-only log, as a `task_submitted` with a higher start number after a final event of the
  same entry. Not fixed yet (see Next).
- Resuming is possible today only for `single-oneshot`, by starting the same key again. An
  iterative variant continues through resume (B-25), which is not written yet, so the rule for a
  second infrastructure failure cannot be carried out for those variants before B-25.
- The cost guard, as B-18 specifies it, counts one budget per entry. With a second start the
  worst case for an entry is two budgets. Not fixed yet (see Next).
- If two runs with the highest start number both have a final event, nothing says which one
  counts. The scorer of #90 accepts the one the closing record names; the choice is left to
  B-18.

**Links:** pull request #95 (the rules and this entry), with the review comments of Wai Yan.
Pull requests #90 (scorer, open) and #91 (start number, merged). Issues #18 (B-18) and #34
(B-34).

**Next:**
- B-18: implement the new criteria. Two points are open and need a decision and a criterion
  first: how the cost guard treats a second start, and when the runner stops the sweep on an
  infrastructure failure that does not go away instead of resuming without end.
- Decide where a broken start rule is reported (the evaluation report, B-37, or the report
  command of B-18) and write the check: a `task_submitted` with a higher start number after a
  final event of the same entry, or a start number above 2. No backlog item has it yet.
- In #90 or a follow-up: bring the refusal message in `scoring/scorer.py` and two docstrings in
  `evaluation/manifest.py` to the wording of the protocol.
- Add "start number", "voided run" and "entry of the manifest" to the glossary of the proposal.

## 2026-12-18: Reference check on the real data

**Members:** Artur Yurchenko built the reference check (B-08). Ivan Logutov ran it on the real
data, reviewed it and fixed the reason code for timeouts.

**Completed:**
- B-08 (#84): `devteam preflight` runs the MBPP+ reference solution of every pool task three
  times against both hidden suites in the Docker sandbox, and runs a function that returns `None`
  against each suite once. It writes the eligible IDs and the excluded IDs with reason codes to
  `var/preflight/` (gitignored), never test text. With `--tasks` it checks only the given tasks
  and writes nothing.

**Experiments and results:**
- The check ran twice on the real data: on 2026-12-17 on the first version of #84, and on
  2026-12-18 with the timeout fix. Each time: 3 reference runs and 1 run of the `None` function
  per task, a scoring time limit of 60 s, at most 20 s per suite, 4 tasks at a time. The first
  check took about 5 minutes together with the data download, the split and the image build
  before it; the second about 5 minutes. Both checks gave the same lists. No model call.
- Before the first check, Ivan ran `devteam data fetch` and `devteam data split` in his clone of
  the repository. It was the first split in this clone. The check's result, which the freeze
  reads, and the scoring and leak audit of later sweeps rest on these hidden records and their
  markers. A second split would replace the markers (entry of 2026-12-14).
- Pool: 378 tasks. Eligible: 373. Excluded: 5.
  - `reference_fails_plus`, 2 tasks (255, 590): the reference fails the MBPP+ script in all
    three runs.
  - `none_passes_plus`, 3 tasks (737, 787, 794): a function that returns `None` passes the MBPP+
    script as we run it, so the script does not tell right from wrong code. Whether the script
    or our harness causes this is checked before the freeze (see Next).
- In the second check, which reports a timeout as `reference_too_slow`, no reference suite of
  any task reached the time limit.
- Eligible tasks by ID range: 7 in 1 to 10, 223 in 11 to 510, 143 in 511 to 974. B-09 needs 100
  held-out tasks from 11 to 510 and 30 dev tasks from 511 to 974. IDs 1 to 10 are not used, so
  the extension list would hold 236 tasks (373 - 7 - 100 - 30; protocol: at most 241).

**Design changes:**
- If the scoring time limit (60 s) stops a suite of a reference run, the task now gets the
  reason code `reference_too_slow`, before the pass and fail checks. Before, it counted as a
  failure, so a reference that never finished was reported as failing and one that timed out
  once as flaky. Which tasks are eligible does not change, only the reason code. A suite that
  finished but took more than 20 s is still checked after pass and fail.
- A task is excluded if a function that returns `None` passes one of its suites
  (`none_passes_asserts`, `none_passes_plus`). This is how we read the B-08 criterion "a
  function that returns `None` fails every pool task": it holds for all 373 eligible tasks. It
  does not hold for 737, 787 and 794, which are excluded. For 255 and 590 the result does not
  show it, because the failing reference is reported first; they are excluded anyway. The
  definition of "eligible" in protocol section 2 and proposal section 5 does not have this rule
  yet and needs it before the protocol is tagged (see Next).

**Obstacles and fixes:**
- The check needs Docker and the hidden data, and CI has no hidden data. Artur had neither on
  his computer, so Ivan ran it. The result is in Ivan's `var/preflight/`, which the freeze
  reads, so Ivan also runs `devteam data freeze` for B-09. The result of the first check is kept
  next to it in `var/preflight-first-check/`.
- The Docker tests build the sandbox image under the same tag, so the two checks used two builds
  of the same Dockerfile and runner: the first `devteam-sandbox:3@sha256:ee7bcf6c…`, the second
  `devteam-sandbox:3@sha256:005d326a…`. The lists did not change.

**Links:** pull request #84, issue #8. Branch commits of #84: 53aa047 (`feat: add reference
check`), ba1dfef (first check) and c93bca1 (timeout fix, second check). "Rebase and merge" gives
them new hashes on `main`.

**Next:**
- Before the freeze, a member looks at the MBPP+ scripts of tasks 737, 787 and 794 by hand. If
  the scripts do not check the result, the tasks stay excluded. If our harness is at fault, we
  fix it and run the check again before the freeze.
- Add the `None` rule to the definition of "eligible" in protocol section 2 and proposal
  section 5 before the protocol is tagged.
- B-09: Artur writes the freeze, Ivan runs it on his computer.

## 2026-12-17: Run-time core, data download and sandbox

This entry covers the development work merged from 2026-12-05 to 2026-12-17. The data split and
the public repository have their own entries of 2026-12-14.

**Members:** Ivan Logutov built the run-time core: settings (B-03), event log and artifact store
(B-11), LLM gateway (B-12), Claude adapter (B-13), budget ledger (B-14), LLM call log (B-15), the
engine (B-10), the part of B-16 that needs no prompt, and the engine entry point and price table
for B-18. Artur Yurchenko built the data download (B-04) and the Docker sandbox (B-06), and
reviewed Ivan's code. Ivan reviewed B-04 and B-06 and added the review fixes. Wai Yan Tun added
the CODEOWNERS file (B-02, #64).

**Completed:**
- Step 0, the contracts between modules (#44), and the CI workflow of B-01 (#47) are merged. The
  entry of 2026-12-05 lists both as in review.
- B-03 (#50): typed settings read from `.env`. The API keys are stored as secrets and checked
  only when a call needs them, so tests and CI run without a key.
- B-11 (#51): SQLite schema with migrations, an append-only, hash-chained event log and a
  content-addressed artifact store. The database rejects updates and deletes.
- B-12 (#53): the LLM gateway with retries, and the scripted LLM that replays a session of
  responses. Tests of the gateway, the engine and `devteam run` use it instead of a provider.
- B-13 (#56): the Claude adapter. The SDK's own retries are off; the gateway retries and logs
  every attempt.
- B-14 (#62): the budget ledger. Before every call the gateway counts the input, limits the
  response to what is left of the run's cap, and refuses the call if less than 2,000 tokens
  would remain.
- B-15 (#58): the LLM call log, one row per attempt, with the request parts tagged by origin for
  the leak audit. A stored response is reused only for the same sweep, task, variant, repetition
  and step.
- B-10 in four parts: state machine and variant configurations (#52), handoff types and the task
  view (#57), event types (#61), and the engine with the check that no scoring module is loaded
  when a run starts (#69).
- B-04 (#65): `devteam data fetch` downloads MBPP-sanitized and MBPP+ at pinned commits and
  checks size and SHA-256. A second run downloads nothing.
- B-06 (#66): the Docker sandbox. Each execution gets a new container without network, with a
  read-only root and limits on time, memory, CPU, processes, scratch space and output. Docker
  tests prove these limits except CPU, where a unit test checks that the limit is passed to
  Docker. CI runs them on the pinned image.
- B-16, first part (#77): the engine is built from the settings in one place, the single agent
  makes one code call and at most one repair call, and `devteam run` starts a run on a public
  task. The command refuses to run until the prompt templates are written, which may happen only
  after B-09 is merged. A test drives `single-oneshot` end to end on the scripted LLM and the
  fake sandbox.
- Preparation for B-18 (#75): `Engine.run_in_sweep` runs a task as part of a sweep, and
  `llm/pricing.py` holds the prices of Claude Haiku 5.5 and Claude Sonnet 5.5.
- Guards: every run-time module is listed in the import contracts (#59), a test checks that every
  module is in exactly one group, such as run-time or scoring (#63), and another that `run`,
  `serve` and `eval` import run-time modules only (#77).
- License: MIT (#49, one criterion of B-02).
- 1,315 tests pass on `main` at c07a33a (after #73); 23 of them need Docker. None of them calls
  a provider.

**Experiments and results:**
- One real model call, made by hand on 2026-12-11 with the `live` test of B-13: it passed, model
  id `claude-haiku-5-5`, 217 input and 10 output tokens, none cached. The count before the call
  also gave 217 input tokens, so the budget's count matched what was billed.
- No pilot and no sweep yet.

**Design changes:**
- Budget (#62): the ledger adds the usage the provider bills, not the count made before the
  call. A response that was billed but cannot be used is counted too.
- Call log (#58): the id of a call is the SHA-256 of its row, so an event that names the call
  puts the whole call under the hash chain.
- Events (#61): `revision_created` carries the run's running token total, for the comparison at
  equal spend. `load_checked` records whether `single-oneshot` code loads, without claiming a
  test result.
- Engine (#69): an error that is not a result of the run, such as a provider or sandbox failure,
  writes no event. The run is left interrupted, and the caller gets its run id. Only an outage
  that outlasts the retries, a Docker daemon failure and a host crash void a run (protocol,
  section 10). On a rejected key or request the sweep runner should stop instead.
- Sweeps (#75): `task_submitted` records the sweep and the repetition of a run. How a voided run
  starts again with a fresh key is left to B-18; the options are in #18.
- Refusals (#77): a refusal gets no repair call and ends the run as `failed`. The wording for
  `docs/protocol.md` is in #16 and must be added before the protocol is tagged.

**Obstacles and fixes:**
- v0.1 was due on 2026-12-13 and is not released. The new date is 2026-12-22. v0.2 (2026-12-27)
  and v1.0 (2027-01-03) keep their dates, which leaves five days between v0.1 and v0.2. The
  schedules in the implementation plan and the proposal are updated (#78).
- Still open for v0.1: B-07 to B-09, the prompt templates of B-16, B-17 to B-21, and B-01, whose
  hash check needs the frozen lists. The hard dependency is B-07, then B-08, then B-09: no prompt
  may be written before the task lists are frozen. The pilot needs the prompt, the scorer (B-17)
  and the sweep runner (B-18).
- B-10 did not fit one pull request of under 400 lines, so it was split into four.
- import-linter follows import chains only from the modules it lists, so a module that nothing
  imports was not covered (#54). All run-time modules are listed now, and a test finds such gaps.
- `devteam run` accepts any public task, also a held-out one. It cannot start a run yet; #76
  (open) will restrict it to the dev list.

**Links:** pull requests #44, #47, #49 to #53, #56 to #59, #61 to #66, #69, #75, #77
and #78 (this entry and the new date). Commits 646eef4
(`main` after #77) and c07a33a (`main` after #73). Notes for the next items in #16, #18, #20 and
#25.

**Next:**
- Artur: B-07 (hidden-test harness), then B-08 and B-09; after that B-17 and B-18.
- Ivan: the read model for the dashboard (#55) and the dev-list check of `devteam run` (#76).
  After B-09 the prompt templates of B-16. Once B-17 and B-18 are in too, the pilot B-19, which
  makes paid calls and needs an explicit OK.
- Wai Yan: B-20, the first dashboard page (notes in #20), and B-21, the v0.1 release.

## 2026-12-14: Data split merged

**Members:** Artur Yurchenko built the data split (B-05): the split command, the signatures, the
leak markers and the self-check. Ivan Logutov reviewed it, pushed the review fixes, and made a
second split refuse to replace hidden records without `--force` (#73).

**Completed:**
- B-05 (#67) is merged into `main` with "Rebase and merge": Artur's commit and 28 review-fix
  commits by Ivan. CI was green, `main` is at 1884c98, and issue #5 is closed.
- `devteam data split` reads the two raw files of `devteam data fetch`. It writes one public
  record per task (task text, function name and parameters) to `data/public/`, and one hidden
  record (the original asserts and their imports, the MBPP+ test script and the reference
  solution, with a random marker line of its own) to `data/hidden/`. A task without a signature
  is excluded, with its reason in `excluded.json`. Before anything is written, the command checks
  every public record for asserts, solution code, hidden test lines and markers. It never writes
  to `splits/`. With `--no-signatures` it writes the public records without signatures, the
  fallback of proposal section 16.
- Finding 10 of the review (#73): every split draws new markers, so a second split would remove
  the markers that the leak audit of an earlier sweep looks for. A second split now refuses to
  replace hidden records unless it is run with `--force`. A first split needs no flag.

**Experiments and results:**
- One run on the real data before the merge, at the head of #67, whose tree is the same as that
  of 1884c98: 378 MBPP+ and 427 MBPP-sanitized tasks read; 378 public and 378 hidden records
  written, all with a signature; 0 tasks excluded; no warnings. Every public record loads through
  `load_public_task`.
- No model call.

**Design changes:**
- Both output folders are replaced as a whole. The split writes each new version next to its
  folder as `.<name>.split-new-*`, moves the old version aside as `.<name>.split-old-*`, and
  swaps back if anything fails or is interrupted, so either both folders are replaced or neither
  is. Leftover `.split-` folders make the next split refuse.
- Paths are compared ignoring case and Unicode form. On macOS, `.../Out` and `.../out` are one
  folder, and without this hidden records could reach the public folder or `splits/`.
- The self-check looks at every line of the asserts and of the imports they need, at the code
  lines of every reference solution and at those of the task's own MBPP+ test script, from 20
  characters on (protocol section 9). The def lines of the function that the tests call hold the
  public signature and are skipped. Docstrings are skipped too, but only real ones: a string at
  the start of an `if` block is code.
- A second split needs `--force` (#73).

**Obstacles and fixes:**
- #67 was built on top of #65 (B-04) and #66 (B-06). After those were merged with "Rebase and
  merge", the branch still held their old commits and conflicted with `main`. It was moved onto
  `main`, without their commits, and pushed with `--force-with-lease`. At the merge it held only
  its own 29 commits.
- Finding 10 was left out of #67 and is fixed in its own pull request (#73).

**Links:** pull requests #67 (B-05) and #73 (finding 10, this entry and the backlog update).
Issue #5 (B-05). Commit 1884c98 (`main` after the merge).

**Next:**
- Artur: B-07 (hidden-test harness), B-08 (reference check) and B-09 (freeze the task lists).
  B-05 and B-06, which they build on, are on `main` now.
- The leak audit of a sweep needs the markers in `data/hidden/`. Run a second split only after
  every sweep made with the current records has been audited.

## 2026-12-14: Public repository and protected `main`

**Members:** Ivan Logutov made the repository public and set up the rules for `main`. Wai Yan Tun
added the CODEOWNERS file (#64, in review).

**Completed:**
- The repository is public since 2026-12-14. Before the switch we checked the history of `main`
  and of every pull request: no `.env`, nothing from `data/`, `var/` or `docs/course/`, and no
  string that looks like a provider key. The course documents do not restrict the visibility of
  the repository, and the project announcement expects a project we can show on GitHub.
- Two GitHub rulesets protect `main` (implementation plan, section 7). The first asks for a pull
  request with one approving review from a member with write access and offers "Rebase and merge"
  only. The second requires the `checks` job of CI to pass and forbids force pushes to `main` and
  its deletion.
- Secret scanning and push protection are switched on for the repository.

**Experiments and results:** none.

**Design changes:**
- Ivan, as repository owner, may merge a pull request without the approving review. He still
  cannot push to `main` directly, and nobody can bypass the CI ruleset.
- The rules that the entry of 2026-12-05 kept by agreement are now enforced by GitHub. A failing
  check blocks the merge, so the open B-01 criterion is met.

**Obstacles and fixes:**
- GitHub offers branch protection, rulesets and CODEOWNERS review requests for a private
  repository only on a paid plan (entry of 2026-12-05). Making the repository public removed that
  limit without a cost.

**Links:** pull requests #64 (CODEOWNERS) and #68 (this entry and the plan change). Issues #1
(B-01) and #2 (B-02).

**Next:**
- Review and merge #64. From then on GitHub requests the reviewers of a guarded path from
  CODEOWNERS.

## 2026-12-05: Implementation plan, module contracts and CI

**Members:** Ivan Logutov wrote the implementation plan, the contracts between modules and the CI
pipeline. Artur Yurchenko joined the repository and is the reviewer of the open pull requests.
Wai Yan Tun is invited.

**Completed:**
- Set up the GitHub repository: 42 issues created from the backlog, labels, and the milestones
  v0.1, v0.2 and v1.0. Every backlog item links its issue.
- Wrote the implementation plan (`docs/implementation-plan.md`): order of work, owners, the
  contracts between modules, and how a change gets from a branch into `main`. Added a pull
  request template that asks for evidence per acceptance criterion.
- Step 0, the contracts in code (#44, in review): the execution types, the sandbox protocol and
  its limits, the public task types, the LLM client types, `TaskSpec`, the engine and read-model
  signatures, a fake sandbox, a fake read model, and the `devteam` command as an `argparse`
  skeleton with one stub per v0.1 subcommand. 90 unit tests.
- B-01, the CI pipeline (#47, in review): one GitHub Actions job runs `uv sync --locked`, `ruff
  check`, `ruff format --check`, `lint-imports` and `pytest` on every push and pull request. A
  unit test compares the frozen task lists with `splits/SHA256SUMS` once they exist.

**Experiments and results:** none yet. No model call has been made.

**Design changes:**
- Points that the plan's section 4 left open are decided in #44: `TaskSpec` has a specification,
  an optional signature, visible examples and held-back checks, the last two as plain text; a
  test result's message is cut to 2,000 characters by the type itself; sandbox limits of zero
  or less are rejected; a run's start time must carry a time zone; `input_tokens` includes
  tokens read from a provider cache, so the budget ledger counts input plus output.
- Every v0.1 subcommand is registered now as a stub that names its backlog item, so each owner
  fills in one function and `cli.py` causes few merge conflicts.
- The hash record for the frozen lists is a file, `splits/SHA256SUMS`, written together with the
  lists in B-09. The hashes also go into this log, as B-09 already says.
- The commit rule in `AGENTS.md` is being changed in #46.

**Obstacles and fixes:**
- `ruff format --check` failed on `main`, because ruff also formats the Python snippets inside
  Markdown files. Fixed in #45. It was merged without a second review, because it blocked the
  first CI run and contains formatter output only.
- GitHub offers branch protection for a private repository only on a paid plan, so the B-01
  criterion "a failing check blocks merging into `main`" is not met. The check result is shown
  on every pull request and we merge only on green by agreement. Issue #1 stays open until this
  is settled.
- pytest tried to collect the contract types `TestCase` and `TestResult` as test classes. They
  now carry `__test__ = False`.
- The `astral-sh/setup-uv` action publishes no moving major tag, so CI pins the full version.
- B-03, B-10 and B-11 wait for #44; B-03 is started on top of its branch.

**Links:** commits `a06c795` (implementation plan), `991be0e` (pull request template), `198e9b0`
(backlog issue links), `d64106f` (plan snippets). Pull requests #43 and #45 (merged), #44, #46 and
#47 (open). Issues #42 (step 0), #1 (B-01), #9 (note on the hash record).

**Next:**
- Review and merge #44, #46 and #47.
- Ivan: B-03 settings, B-10 domain types and engine, B-11 event log and artifact store.
- Artur: B-06 sandbox image and Docker runner, built against the contract in #44.
- Wai Yan: B-02 repository housekeeping, B-04 data download.

## 2026-11-29: First commits and decisions on open points

**Members:** Ivan Logutov.

**Completed:**
- Made the first five commits: proposal, protocol with requirements and backlog, scaffolding,
  package skeleton, progress log.
- Replaced the list of questions for the instructor with our own decisions and their reasons
  (proposal, section 16).

**Experiments and results:** none yet.

**Design changes:**
- The points the course requirements leave open are now team decisions, not open questions. The
  main ones: what "matched budget" means, showing agents the function name and parameter names,
  the metric definitions, the provider, independent checks for a user's own task, MBPP+ as the
  additional tests, and recorded model sessions for the journey tests.
- v1.0 moved from 2027-01-10 to 2027-01-03. Presentations are expected in early January and the
  exact dates are not known, so everything a presentation needs is planned one week earlier. The
  week of January 4 is a buffer, and the extension-set sweep moved into it.
- Usability sessions moved to the week of December 28; participants are recruited in early
  December.
- If the pilot shows that many dev tasks fail only because the task text does not fix the output
  format, the team decides before the protocol is frozen whether to show one original assert as
  a public example. Before, this was a question for the instructor.

**Obstacles and fixes:**
- The previous entry planned to send questions to the instructor. We dropped that step: the
  course leaves these points to the team, and the proposal states every decision with its reason.

**Links:** commits `65dc303`, `f8ddb79`, `8ee1b50`, `f5d9bb5`, `ae748b4` (the first five). The
changes described here are in the commit that adds this entry.

**Next:**
- Team review of the proposal and confirmation of responsibilities.
- Create the GitHub repository, issues and milestones from the backlog.
- Recruit three usability participants.
- Start backlog items B-01 to B-07 (CI, settings, data fetch and split, sandbox, hidden-test
  harness).

## 2026-11-28: Requirements analysis and project setup

**Members:** Ivan Logutov.

**Completed:**
- Read the course requirements for topic 7 and the instructor's announcement, and turned them into
  a checklist with IDs (`docs/requirements.md`), including ambiguous points and our reading of
  each.
- Compared three architecture options and chose one (see design changes).
- Drafted the project proposal (`docs/proposal.md`) and the evaluation protocol
  (`docs/protocol.md`).
- Created the repository skeleton: package layout with stub modules and tooling configuration.
  Two import contracts are configured that will keep run-time code away from hidden tests and
  scores; they pass trivially for now, because the stubs import nothing.
- Wrote the backlog with acceptance criteria for v0.1 and outlines for v0.2 and v1.0
  (`docs/backlog.md`).
- Added shared instructions for AI assistants (`AGENTS.md`, `CLAUDE.md`).
- Had the draft documents reviewed in four independent passes (evaluation plan, requirement
  coverage, an instructor's view with a fact check, skeleton and tooling) and revised them.

**Experiments and results:** none yet.

**Design changes:** these are the initial decisions.
- Own orchestration core in Python (explicit state machine), SQLite append-only event log,
  FastAPI + HTMX dashboard, one process. Chosen over a framework-based stack (LangGraph +
  Streamlit) because history, budget accounting and the hidden-test boundary must be auditable,
  and over a React + Postgres stack because of the time available before the presentations.
- Docker for the sandbox. A plain subprocess has no portable way to block network access, and
  cloud sandboxes would break the reproducible local startup.
- Claude for official evaluation runs, Gemini as a second adapter.
- One model for every role and every variant in the benchmark: Claude Haiku 5.5, because the full
  protocol on a larger model does not fit the budget. A pilot measures how much room for
  improvement it leaves.
- 100 held-out tasks from MBPP's official test range, sampled from tasks that also have MBPP+
  tests and whose reference solution passes in our sandbox, frozen before any prompt exists.
- After the review: the comparison is made at equal actual spend as well as at an equal cap; the
  decision rule is written down before any held-out run; the leak audit separates real leaks from
  material the model reproduces from memory; scores live in a separate database.

**Obstacles and fixes:**
- Exact presentation dates are not announced yet. Milestones assume v1.0 by 2027-01-10; the
  question is on the list for the instructor.
- The review found that two safeguards would not have worked as first written: the leak audit
  would have fired on every run, and a resumed sweep could have reused the answer of one
  repetition for another. Both are redesigned in `docs/protocol.md`.
- Responsibilities are proposed in the proposal and still need to be confirmed by the team.

**Links:** commits `65dc303` (proposal), `f8ddb79` (protocol, requirements, backlog), `8ee1b50`
(README, assistant instructions, ignore rules), `f5d9bb5` (package skeleton and tooling). No
issues yet; they are created from the backlog next week.

**Next:**
- Team review of the proposal and confirmation of responsibilities.
- Send the open questions to the instructor.
- Create the GitHub repository, issues and milestones from the backlog.
- Start backlog items B-01 to B-07 (CI, settings, data fetch and split, sandbox, hidden-test
  harness).

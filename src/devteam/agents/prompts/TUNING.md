# Tuning log

One entry per version of the templates in this folder, newest first. Templates are tuned on dev
tasks only, and every variant gets the same number of tuning rounds (docs/protocol.md, section 5).
A round is one change of the templates made after looking at dev results. Every round gets a new
version in `VERSION`.

## v1 · 2026-12-23 · round 0

- **Kinds:** `code` and `repair`, used by `single-oneshot`. The loop's kinds come with B-22 and
  B-23. `repair.txt` of `v1` repairs the answer of the code call only: a repair for the loop's
  calls changes it, and so the version.
- **Written by:** Ivan Logutov (B-16, issue #16).
- **Based on:** the placeholders in `README.md`, the sandbox (the image in
  `src/devteam/sandbox/image/Dockerfile` has Python 3.13, the standard library and numpy; the
  Docker runner starts it without a network) and the text and signature of dev tasks 554, 558,
  564 and 566. No model was called while it was written, and no held-out or extension task was
  opened.
- **Dev results:** none used. This is the starting version, not a tuning round. One run on dev
  task 554 showed that a run works (B-16); it was not scored and changed nothing.
- **Why no round:** every variant must get the same number of rounds, and the loop's templates do
  not exist yet. A round for `single-oneshot` alone would give it a round the other variants do
  not get. The pilot (B-19) runs on this version.
- **Choices:**
  - `code.txt` says nothing about roles, the loop, attempts or the budget, so that all five
    variants can share it.
  - The task comes last, after a line that names the parts that follow if there are any. An
    empty signature or empty examples then leave no heading without content.
  - The schema reaches the model without descriptions, so the template says what `code` holds: a
    complete module, the function with exactly the given name and parameters, its imports, and
    no Markdown, no tests, no example calls, no `input()` and no `print()`.
  - `repair.txt` repeats the same four rules, shows the earlier answer between `<answer>` tags and
    the problems, one per line, and asks for the answer again. It says nothing about the logic of
    the code: `single-oneshot` has no feedback.
- **Known limit:** visible examples of a dashboard task follow the task text with no label of
  their own, so the model may read them as part of the task. Benchmark tasks have none.

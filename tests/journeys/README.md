# User journey tests

End-to-end tests for the five required journeys defined in `docs/proposal.md`, section 11, one
file each. They run against the real application. A scripted LLM replays a recorded session from
`fixtures/`, so inputs and expected outcomes are identical on every run.

| # | Journey | Fixture |
|---|---|---|
| 1 | From task to approved export | `j1_palindrome.json` |
| 2 | Failing implementation, tester feedback, corrected patch | `j2_duration.json` |
| 3 | Sandbox timeout | `j3_digits.json` |
| 4 | Interrupted run and recovery | `j1_palindrome.json` |
| 5 | Replay a failure and retry from a checkpoint | `j5_duration_failed.json` |

- The journey tasks are our own and are not taken from the benchmark.
- A recorded session belongs to one version of the prompts. When a prompt changes, the session is
  recorded again and reviewed.
- Journeys 1 to 3 are also shown live with a real model at the demonstration.

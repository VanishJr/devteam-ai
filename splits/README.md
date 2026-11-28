# Frozen task lists

Task-ID lists for the benchmark. IDs only: no task text, tests or solutions.

| File | Content | Created by |
|---|---|---|
| `heldout_100.txt` | 100 held-out MBPP task IDs from MBPP's test range, used for the primary result | backlog B-09 |
| `dev.txt` | 30 task IDs from MBPP's train and validation ranges, for prompt development, the pilot and the dress rehearsal | backlog B-09 |
| `extension.txt` | All other eligible task IDs, for the secondary analysis | backlog B-09 |

Rules:

- A task can enter a list only if its reference solution passed the reference check (backlog
  B-08).
- The lists are sampled once with a fixed seed, committed together, and then never changed. The
  freeze command refuses to overwrite them, and CI checks their hashes.
- They are committed before any prompt exists; the commit is recorded in `PROGRESS.md`.
- Prompts are never developed or tuned on held-out or extension tasks.

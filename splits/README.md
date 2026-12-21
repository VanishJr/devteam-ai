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

## How the lists are drawn

`uv run devteam data freeze` (backlog B-09, `src/devteam/benchmark/freeze.py`) reads the eligible
task IDs of the reference check (`uv run devteam preflight`) and nothing else.

- Every eligible task gets a draw key: the SHA-256 of `<seed>:<task ID>`. The seed is the constant
  `SEED` in `freeze.py`, `GenAI_DSC120C_04 B-09`: our group and the backlog item, so that it is
  visibly not picked among several tries. It was fixed in the pull request of the command, before
  the real draw, and no option changes it.
- `heldout_100.txt`: the 100 eligible tasks with IDs 11 to 510 that have the lowest keys.
- `dev.txt`: the 30 eligible tasks with IDs 511 to 974 that have the lowest keys.
- `extension.txt`: every other eligible task, except IDs 1 to 10.
- Each list holds its IDs in ascending order, one per line, with Unix line ends.
  `.gitattributes` keeps the Unix line ends on Windows too. `SHA256SUMS` holds the hash of each
  list as `shasum -a 256` prints it.

The lists depend only on the eligible IDs and the seed. The draw ranks the IDs by their keys and
each list is sorted, so the order of the input does not matter. It uses no random number generator
and no `hash()`, only SHA-256, so neither the operating system, `PYTHONHASHSEED` nor the Python
version changes it. The command writes all four files or none, and refuses if any of them exists.

## How to check them

```bash
(cd splits && shasum -a 256 -c SHA256SUMS)    # the lists match their recorded hashes
printf '%s' 'GenAI_DSC120C_04 B-09:11' | shasum -a 256   # the draw key of task 11, by hand
```

CI checks the hashes on every run (`tests/unit/test_frozen_lists.py`). It also draws the lists
again from their own IDs (`tests/unit/test_freeze.py`): the eligible IDs outside 1 to 10 are
exactly the IDs of the three lists, so this needs no check result.

With the check result in `var/preflight/`, the whole draw can be repeated in a temporary folder,
from the root of the repository:

```bash
tmp=$(mktemp -d)
uv run devteam data freeze --folder "$tmp"
diff -r -x README.md -x '.*' splits "$tmp" && echo identical
```

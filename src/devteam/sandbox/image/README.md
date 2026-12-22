# Sandbox image

The image in which generated code and tests run (backlog B-06). The host side that starts
the containers is [`../docker_runner.py`](../docker_runner.py).

- `Dockerfile`: the Python 3.13 slim base image pinned by digest, numpy pinned to 2.5.5 (the
  MBPP+ hidden tests need it; it is the only third-party package), a non-root user with uid
  10001, and one thread for numpy's math libraries. The same image runs the agents' own tests
  and the scoring, so code behaves the same in both.
- `runner.py`: reads the code and the tests as JSON on stdin, loads the code, runs each test
  and prints one JSON line per finished test. It runs only inside the container.

Build it from the repository root:

```bash
docker build --provenance=false --tag devteam-sandbox:3 src/devteam/sandbox/image
```

`--provenance=false` makes a build from the cache give the same image ID again. By default
BuildKit adds a record with the build time, so every build gets a new ID. The flag needs
BuildKit, Docker's default builder since version 23; the old builder rejects it.

When the Dockerfile or the runner changes, raise the tag number here and in `DEFAULT_IMAGE` in
`docker_runner.py`.

A sandbox reads the tag at its first execution or `image_ref()` call (and again at each later
call until Docker names an image ID), and starts every container from that image ID. Each report
names the image as tag and ID (`devteam-sandbox:3@sha256:...`). An image built under the same
tag with another ID is used by the next new sandbox: the next command, or the dashboard after a
restart. A sandbox in use never runs it. It keeps its own image as long as Docker keeps it; with
the containerd image store, Docker removes the old image at the new build if no other tag names
it, and the sandbox then stops with an error. A build gets another ID when a file changed, and
also when the build cache was cleared. So do not build the sandbox image while a sweep, a
preflight, a scoring pass or the dashboard runs. The docker tests build their own tag and leave
`devteam-sandbox:3` alone.

## What every container gets

One new container per execution, removed afterwards. The values come from `SandboxLimits`.

| Setting | Flag | Default |
|---|---|---|
| No network | `--network=none` | |
| Read-only root filesystem | `--read-only`, `--ipc=none` (no `/dev/shm`) | |
| Scratch area, the only writable place | `--tmpfs=/scratch:...,size=` | 16 MB |
| Memory, swap disabled | `--memory`, `--memory-swap` (equal) | 256 MB |
| CPU | `--cpus` | 1 |
| Processes and threads | `--pids-limit` | 64 |
| No Linux capabilities, no new privileges | `--cap-drop=ALL`, `--security-opt=no-new-privileges` | |
| Non-root user | `--user=10001:10001` | |
| Wall-clock time | the host kills the container | 10 s |
| Captured output | the runner cuts and flags it, then stops | 1 MB |

No folder of the host is mounted: the code and tests arrive on stdin. Every limit is proven by
a test in `tests/integration/test_docker_sandbox.py` (`uv run pytest -m docker`).

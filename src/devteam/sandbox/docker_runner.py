"""Docker implementation of the sandbox.

One disposable container per execution: no network, read-only root filesystem with a
small scratch area, memory limit with swap disabled, CPU and process limits, all
capabilities dropped, non-root user. Docker has no run-time limit of its own, so the host
stops the container at the wall-clock limit. The test that was running is recorded as a
timeout and later tests as not run.

Requirements (docs/requirements.md): N1, N2, E4.
"""

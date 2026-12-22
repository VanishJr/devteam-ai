# Sandbox image for generated code and tests (backlog B-06). See README.md in this folder.
#
# Build it from the repository root:
#   docker build --provenance=false --tag devteam-sandbox:3 src/devteam/sandbox/image
#
# The base image is pinned by digest and numpy by version, so that code runs in the same
# environment on every machine and in CI. Change the tag in docker_runner.py
# (DEFAULT_IMAGE) whenever this file or runner.py changes.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# The MBPP+ hidden tests need numpy. It is the only third-party package.
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore \
        numpy==2.5.5

# The user that runs the code: no home folder, no login shell, no root rights.
RUN groupadd --gid 10001 sandbox \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin sandbox

COPY runner.py /opt/devteam/runner.py

# /scratch is the only writable place at run time (a small tmpfs mounted by the host).
# One thread for numpy's math libraries: deterministic, and threads count against the
# process limit.
ENV HOME=/scratch \
    TMPDIR=/scratch \
    OPENBLAS_NUM_THREADS=1 \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1

USER 10001:10001
WORKDIR /scratch

# -I: isolated mode, ignores PYTHON* variables and the user's site folder.
# -B: write no .pyc files (the root filesystem is read-only anyway).
ENTRYPOINT ["python", "-I", "-B", "/opt/devteam/runner.py"]

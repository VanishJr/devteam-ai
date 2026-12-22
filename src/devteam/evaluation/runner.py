"""Resumable sweep over tasks, variants and repetitions.

A sweep is every variant times every task times every repetition. Before the first call
the runner writes a manifest of the official runs. It refuses to start when runs times
token cap times output price exceeds the USD cap. Variants are interleaved in a seeded
order. When every entry of the manifest has a run that counts (docs/protocol.md, section
10), the sweep is closed and the head hash of its event log is recorded; only a closed
sweep can be scored.

Run-time code: never imports scoring code and never reads scores.

Requirements (docs/requirements.md): E1, E2, E3, N5.
"""

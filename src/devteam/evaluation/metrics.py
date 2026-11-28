"""Metrics and paired statistics.

Reads the scores database (read-only) and the event log. Pass rate, pass rate at equal
spend, valid-code rate, regression rate, iterations, cost, collaborative overhead,
execution cost and agent-test quality, with paired bootstrap intervals over tasks. Only
runs listed in the sweep manifest count. Definitions are in docs/protocol.md, sections 6
to 8.

Requirements (docs/requirements.md): E1, N7.
"""

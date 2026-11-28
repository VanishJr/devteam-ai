"""MBPP data pipeline.

Only `devteam.benchmark.public` may be imported by run-time code. The fetch and split
modules handle raw data that contains hidden tests. Keep this file free of imports, so
that importing `public` never loads them.
"""

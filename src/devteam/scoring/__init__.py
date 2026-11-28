"""Independent scoring: reads hidden tests and reference solutions.

Must never be imported by run-time code (agents, orchestrator, llm, web,
evaluation.runner). import-linter enforces this (see pyproject.toml). Keep this file
free of imports.
"""

"""The sandbox image: its Dockerfile and the test runner that runs inside the container.

A package only so that the import contracts also cover `runner.py`
(tests/unit/test_import_contracts.py). Nothing here is imported on the host: `runner.py`
runs as a script inside the container, never on the host (AGENTS.md rule 3).
"""

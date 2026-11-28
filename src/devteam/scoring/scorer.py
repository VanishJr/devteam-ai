"""Run saved code revisions against hidden tests in the sandbox.

Runs as its own command, only on a finished run or a closed sweep. Both suites are run:
the original MBPP asserts one by one, and the MBPP+ test script, which counts as passed
only if its final line is printed. Also checks how many agent-written tests the reference
solution passes.

Results go to a separate scores database that holds test numbers and outcomes, never test
text. Nothing flows back into the agent loop.

Requirements (docs/requirements.md): F8, N4, N7, E1.
"""

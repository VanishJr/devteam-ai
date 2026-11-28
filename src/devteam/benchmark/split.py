"""Split raw data into a public part and a hidden part.

The public folder gets the task text, the function name and the parameter names. The
hidden folder gets the tests and the reference solutions, each record with a unique
random marker line for the leak audit. The signature is read from the `def` line of the
MBPP+ reference solution; annotations and docstrings are dropped.

The command checks its own output and fails if a public record contains an assert,
solution code or a marker. It never writes to splits/.

Requirements (docs/requirements.md): D1, N4.
"""

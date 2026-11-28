"""The five variants as configurations of one engine.

`single-oneshot`, `single-iter`, `team-notester`, `team-noplanner` and `team`. The four
iterative ones make the same sequence of calls from the same templates and differ in two
switches only: whether there is a plan call, and whether the tests are written without
sight of the code. They share the engine, the token cap, the sandbox and the logging.

Requirements (docs/requirements.md): F12, E2, E3.
"""

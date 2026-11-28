"""Runtime settings loaded from the environment.

Holds the provider, the model, the effort level, the token cap, the iteration limit, the
USD cap per sweep, the sandbox limits and the public data and state folders. Secrets come
from .env and are never stored in code. See .env.example for every variable.

There is deliberately no setting for the hidden or raw data folders. Only the scoring
and data modules resolve those, so run-time code has no path to hidden tests.

Requirements (docs/requirements.md): N5, N6, N8.
"""

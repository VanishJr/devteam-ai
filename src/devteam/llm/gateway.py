"""Errors that a provider call can raise. The gateway itself arrives in the next step.

An adapter turns the errors of its SDK into the two types defined here:
`TransientProviderError` for a rate limit or a server error, `ProviderError` for
everything else. The scripted LLM raises them from an error step of its session.

Requirements (docs/requirements.md): N5, N6.
"""


class ProviderError(Exception):
    """A provider call failed and repeating it would not help: bad request, bad key."""


class TransientProviderError(ProviderError):
    """A provider call failed for a reason that may pass: rate limit or server error."""

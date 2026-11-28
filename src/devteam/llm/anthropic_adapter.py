"""Claude adapter built on the official `anthropic` SDK.

Used for the official evaluation runs. Reports input and output tokens, including
thinking tokens, back to the budget ledger, and stores the model id the provider returns.

In benchmark mode: one model, a pinned effort level, no prompt caching, no fallback
model. The SDK's own retries are off; the gateway retries and logs every attempt.

Requirements (docs/requirements.md): N5, N6.
"""

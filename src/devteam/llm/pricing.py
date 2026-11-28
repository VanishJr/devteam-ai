"""Price table per model, in USD per million tokens.

The one place that knows prices. Used for cost reports and for the sweep cost guard,
which bounds a sweep by runs times token cap times output price.

Requirements (docs/requirements.md): N5, N8.
"""

"""Record of every attempt of every LLM request and response.

Stores the model configuration, the effort level, the prompt version, the token usage and
the parts of the request, each tagged by origin: our template, a public task field, model
output or sandbox output. The leak audit relies on these tags. Rows are persisted through
`devteam.storage`.

A stored response is reused only for the same sweep, task, variant, repetition and step
number. This lets an interrupted sweep resume without paying twice, while two repetitions
with identical prompts still make two provider calls.

Requirements (docs/requirements.md): N3, N6.
"""

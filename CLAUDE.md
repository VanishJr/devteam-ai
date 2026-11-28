@AGENTS.md

## Claude Code

- **Attribution is off.** Each team member disables it in their own `.claude/settings.local.json`
  (gitignored). Do not add trailers by hand either.

  ```json
  { "attribution": { "commit": "", "pr": "", "sessionUrl": false } }
  ```

- Load the `claude-api` skill before editing `src/devteam/llm/anthropic_adapter.py`. Model IDs and
  request parameters change often.
- Benchmark mode uses exactly one model. Do not add fallback models or prompt caching to the
  adapter, even where the skill suggests them by default, and keep the SDK's own retries off: the
  gateway retries and logs every attempt (`docs/protocol.md`, section 4).
- Use plan mode for changes to `src/devteam/scoring/`, `src/devteam/benchmark/` and
  `src/devteam/llm/budget.py`. Mistakes there invalidate the evaluation.
- Personal settings belong in `.claude/settings.local.json`. Shared team settings, if we add any,
  go in `.claude/settings.json`.

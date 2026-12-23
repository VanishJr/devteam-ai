# Prompt templates

Versioned prompt templates live here. There is one template per kind of call (plan, code, tests,
change request, revise), shared by every variant, plus the repair call after output that failed
validation.

- The first templates were written after the task lists were frozen (backlog B-09). If a file
  is missing or not valid, no run can start.
- Every change to a template gets a new version id.
- The version id is saved with every LLM call (requirement N6).
- Templates are developed on the dev set only, never on held-out or extension tasks.
- Every variant gets the same number of tuning rounds. Rounds and their dev results are recorded
  in the tuning log, `TUNING.md`.

## Files

`devteam/agents/templates.py` reads `VERSION` and the `.txt` file of each kind; changing a
template needs no code change. The team's kinds (plan, tests, change request, revise) are added
with B-22. No application code reads `TUNING.md`; only `tests/unit/test_prompt_files.py` does.

| File | Content |
|---|---|
| `VERSION` | The version id of the whole set, on one line, for example `v1` |
| `code.txt` | The first code call |
| `repair.txt` | The one repair call. A refusal gets none |
| `TUNING.md` | The tuning log: one entry per version, with its round and dev results |

## Placeholders

A template is plain text with placeholders written `${name}`. Each placeholder becomes its own
part of the request, tagged with the origin of its value for the leak audit. Values are filled
in one pass, so a placeholder inside a value stays plain text. Every template must use
`${task}`; another placeholder, or a `${` that is not one, is an error when loading. The output
schema has no titles or descriptions, so all wording the model sees is in these files.

An empty value is left out, but the template text around it stays. A heading of its own for
`${signature}` or `${examples}` would therefore stand alone when the value is empty. The templates
put the task last and say in the line before it which parts follow if there are any.
`tests/unit/test_prompt_files.py` checks the templates of this folder.

| Placeholder | Value | Origin | Kinds |
|---|---|---|---|
| `${task}` | The task text | `task_field` | all |
| `${signature}` | The def line, for example `def add(a, b):`; empty if the task has none | `task_field` | all |
| `${examples}` | The visible examples, one per line; empty for benchmark tasks | `task_field` | all |
| `${output}` | The response that failed validation | `model_output` | repair |
| `${problems}` | Why it failed: one `field: error type` per line, such as `code: missing` or `json_invalid`; no wording of ours | `model_output` | repair |

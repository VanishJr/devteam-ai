# Prompt templates

Versioned prompt templates live here. There is one template per kind of call (plan, code, tests,
change request, revise), shared by every variant.

- No template is written before the task lists are frozen (backlog B-09).
- Every change to a template gets a new version id.
- The version id is saved with every LLM call (requirement N6).
- Templates are developed on the dev set only, never on held-out or extension tasks.
- Every variant gets the same number of tuning rounds. Rounds and their dev results are recorded
  in a tuning log in this folder.

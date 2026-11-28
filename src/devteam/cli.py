"""Command-line entry point (`devteam`).

Planned subcommands, each added by its backlog item:

- run-time side: `serve` (dashboard), `run` (one task), `eval` (sweep);
- data side: `data fetch`, `data split`, `data freeze`;
- scoring side: `preflight` (reference check), `score`, `audit`, `report`.

Each subcommand imports only the modules it needs, inside its own function. A `run`,
`eval` or `serve` process therefore never loads scoring code, and the engine checks this
at the start of every run.

Requirements (docs/requirements.md): N8, E1, E2, E3.
"""


def main() -> None:
    """Entry point stub; subcommands arrive with their backlog items."""
    raise SystemExit("devteam: not implemented yet, see docs/backlog.md")

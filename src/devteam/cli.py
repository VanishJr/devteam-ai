"""Command-line entry point (`devteam`).

Subcommands, each filled in by its backlog item:

- run-time side: `serve` (dashboard), `run` (one task), `eval` (sweep);
- data side: `data fetch`, `data split`, `data freeze`;
- scoring side: `preflight` (reference check), `score`, `report`. `audit` follows later;
- `demo` runs `eval`, `score` and `report` one after the other, each in its own process.

How to add or fill in a subcommand: write one function `cmd_<name>(args) -> int` that
returns the exit code, and register it with one `_register` line in `build_parser`.
`_register` returns the subcommand's parser, so its arguments are added right below.

Each function imports the modules it needs inside its own body. A `run`, `eval` or
`serve` process therefore never loads scoring code, and the engine checks this at the
start of every run. Keep the imports at the top of this file free of `devteam`
subpackages.

Requirements (docs/requirements.md): N8, E1, E2, E3.
"""

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from devteam import __version__

CommandFunction = Callable[[argparse.Namespace], int]


def _not_implemented(command: str, backlog_item: str) -> int:
    """Say which backlog item brings the command and return a failing exit code."""
    print(
        f"devteam {command}: not implemented yet, arrives with {backlog_item} (docs/backlog.md)",
        file=sys.stderr,
    )
    return 1


def cmd_serve(args: argparse.Namespace) -> int:
    """Start the dashboard."""
    from devteam.web.app import serve_command

    return serve_command(args.host, args.port)


def cmd_run(args: argparse.Namespace) -> int:
    """Run one variant on one public benchmark task."""
    from devteam.orchestrator.launch import run_command

    return run_command(args.task, args.variant)


def cmd_eval(args: argparse.Namespace) -> int:
    """Run a sweep: variants over a task list for a number of repetitions."""
    from devteam.evaluation.runner import eval_command

    return eval_command(
        task_list=args.list,
        limit=args.limit,
        variants=args.variants,
        repetitions=args.repetitions,
        seed=args.seed,
        official=args.official,
        resume=args.resume,
    )


def cmd_data_fetch(args: argparse.Namespace) -> int:
    """Download MBPP and MBPP+ into the raw data folder."""
    from devteam.benchmark import fetch

    return fetch.main()


def cmd_data_split(args: argparse.Namespace) -> int:
    """Write public and hidden records to separate folders."""
    from devteam.benchmark import split

    return split.main(with_signatures=not args.no_signatures, force=args.force)


def cmd_data_freeze(args: argparse.Namespace) -> int:
    """Sample and freeze the held-out, dev and extension lists."""
    from devteam.benchmark import freeze

    return freeze.main(folder=args.folder)


def cmd_preflight(args: argparse.Namespace) -> int:
    """Check every reference solution against its hidden tests."""
    from devteam.scoring import preflight

    return preflight.main(jobs=args.jobs, task_ids=args.tasks)


def cmd_score(args: argparse.Namespace) -> int:
    """Run saved revisions against the hidden tests."""
    from devteam.scoring.scorer import score_command

    return score_command(sweep=args.sweep, run=args.run)


def cmd_report(args: argparse.Namespace) -> int:
    """Print pass rate, tokens and USD per variant for a scored sweep."""
    from devteam.evaluation.report import report_command

    return report_command(sweep=args.sweep)


def cmd_demo(args: argparse.Namespace) -> int:
    """Run the one-shot agent on five dev tasks, score the code and print the scores."""
    from devteam.demo import demo_command

    return demo_command()


def _positive_int(text: str) -> int:
    """Parse a whole number from 1 up, for options such as `--jobs`."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole number: {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, got {value}")
    return value


def _non_negative_int(text: str) -> int:
    """Parse a whole number from 0 up, for options such as `--seed`."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole number: {text!r}") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, got {value}")
    return value


def _register(
    group: argparse._SubParsersAction,
    name: str,
    function: CommandFunction,
    help_text: str,
) -> argparse.ArgumentParser:
    """Add one subcommand to `group` and return its parser for further arguments."""
    parser = group.add_parser(name, help=help_text, description=help_text)
    parser.set_defaults(function=function)
    return parser


def build_parser() -> argparse.ArgumentParser:
    """Build the parser with every subcommand registered."""
    parser = argparse.ArgumentParser(
        prog="devteam", description="DevTeam AI: planner, coder and tester agents."
    )
    parser.add_argument("--version", action="version", version=f"devteam {__version__}")
    commands = parser.add_subparsers(metavar="COMMAND", required=True)

    serve = _register(commands, "serve", cmd_serve, "start the dashboard")
    serve.add_argument(
        "--host", default="127.0.0.1", help="default: 127.0.0.1 (this computer only)"
    )
    serve.add_argument("--port", type=int, default=8000, help="default: 8000")
    run = _register(commands, "run", cmd_run, "run one variant on one task")
    run.add_argument("--task", type=int, required=True, help="ID of a public benchmark task")
    run.add_argument("--variant", default="single-oneshot", help="default: single-oneshot")
    sweep = _register(commands, "eval", cmd_eval, "run a sweep over a task list")
    start_or_resume = sweep.add_mutually_exclusive_group(required=True)
    start_or_resume.add_argument(
        "--list",
        choices=["dev", "heldout_100", "extension"],
        help="start a new sweep over this frozen list in splits/",
    )
    start_or_resume.add_argument(
        "--resume", metavar="SWEEP_ID", help="continue an open sweep with its own manifest"
    )
    sweep.add_argument(
        "--limit",
        type=_positive_int,
        default=None,
        metavar="N",
        help="only the first N tasks of the dev list (default: every task)",
    )
    sweep.add_argument(
        "--variants", nargs="+", default=None, metavar="VARIANT", help="variants of a new sweep"
    )
    sweep.add_argument(
        "--repetitions", type=_positive_int, default=None, help="repetitions of a new sweep"
    )
    sweep.add_argument(
        "--seed",
        type=_non_negative_int,
        default=None,
        help="seed of the run order of a new sweep (default: drawn at random and recorded)",
    )
    sweep.add_argument(
        "--official",
        action="store_true",
        help="needed for heldout_100 and extension: their runs cannot be undone",
    )

    data = commands.add_parser("data", help="fetch, split and freeze benchmark data")
    data_commands = data.add_subparsers(metavar="COMMAND", required=True)
    _register(data_commands, "fetch", cmd_data_fetch, "download MBPP and MBPP+")
    split = _register(data_commands, "split", cmd_data_split, "write public and hidden records")
    split.add_argument(
        "--no-signatures",
        action="store_true",
        help="leave the function signature out of the public records (fallback)",
    )
    split.add_argument(
        "--force",
        action="store_true",
        help="replace the records of an earlier split; their markers are lost, so audit "
        "every sweep run with them first",
    )
    freeze = _register(data_commands, "freeze", cmd_data_freeze, "freeze the task lists")
    freeze.add_argument(
        "--folder",
        type=Path,
        default=None,
        metavar="DIR",
        help="write the four files into this folder instead of splits/, for example to check "
        "that a second draw gives the same files",
    )

    preflight = _register(commands, "preflight", cmd_preflight, "check the reference solutions")
    preflight.add_argument(
        "--jobs",
        type=_positive_int,
        default=None,
        help="tasks checked at the same time (default: DEVTEAM_SWEEP_CONCURRENCY)",
    )
    preflight.add_argument(
        "--tasks",
        type=_positive_int,
        nargs="+",
        default=None,
        metavar="TASK_ID",
        help="check only these tasks; prints the result and writes nothing",
    )
    score = _register(commands, "score", cmd_score, "score saved revisions on hidden tests")
    sweep_or_run = score.add_mutually_exclusive_group(required=True)
    sweep_or_run.add_argument("--sweep", metavar="SWEEP_ID", help="score a closed sweep")
    sweep_or_run.add_argument("--run", metavar="RUN_ID", help="score one finished benchmark run")
    report = _register(commands, "report", cmd_report, "print the metrics of a scored sweep")
    report.add_argument("--sweep", metavar="SWEEP_ID", required=True, help="a scored sweep")
    demo_help = "run single-oneshot on five dev tasks and print the scores (paid model calls)"
    _register(commands, "demo", cmd_demo, demo_help)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Parse the command line, call the chosen subcommand, return its exit code."""
    args = build_parser().parse_args(argv)
    return args.function(args)


if __name__ == "__main__":  # `devteam demo` starts the other commands this way
    sys.exit(main())

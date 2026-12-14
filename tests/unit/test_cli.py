"""`devteam.cli` is an argparse skeleton with one function per subcommand."""

import subprocess
import sys

import pytest

from devteam import cli

SUBCOMMANDS = [
    (["serve"], cli.cmd_serve, "B-20"),
    (["run"], cli.cmd_run, "B-16"),
    (["eval"], cli.cmd_eval, "B-18"),
    (["data", "fetch"], cli.cmd_data_fetch, "B-04"),
    (["data", "split"], cli.cmd_data_split, "B-05"),
    (["data", "freeze"], cli.cmd_data_freeze, "B-09"),
    (["preflight"], cli.cmd_preflight, "B-08"),
    (["score"], cli.cmd_score, "B-17"),
    (["report"], cli.cmd_report, "B-18"),
]


@pytest.mark.parametrize(("argv", "function", "backlog_item"), SUBCOMMANDS)
def test_each_subcommand_has_its_own_function(argv, function, backlog_item) -> None:
    args = cli.build_parser().parse_args(argv)

    assert args.function is function


# Subcommands whose backlog item has landed are no longer stubs.
IMPLEMENTED = {"B-04", "B-05"}
STUBS = [command for command in SUBCOMMANDS if command[2] not in IMPLEMENTED]


@pytest.mark.parametrize(("argv", "function", "backlog_item"), STUBS)
def test_a_stub_subcommand_fails_and_names_its_backlog_item(
    argv, function, backlog_item, capsys
) -> None:
    exit_code = cli.main(argv)

    message = capsys.readouterr().err
    assert exit_code == 1
    assert f"devteam {' '.join(argv)}: not implemented yet" in message
    assert f"arrives with {backlog_item} " in message


def test_help_lists_every_top_level_subcommand(capsys) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--help"])

    help_text = capsys.readouterr().out
    assert exit_info.value.code == 0
    for name in ["serve", "run", "eval", "data", "preflight", "score", "report"]:
        assert name in help_text


@pytest.mark.parametrize("argv", [[], ["data"], ["no-such-command"]])
def test_a_missing_or_unknown_subcommand_is_a_usage_error(argv, capsys) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)

    assert exit_info.value.code == 2
    assert "usage: devteam" in capsys.readouterr().err


def test_version_flag_prints_the_version(capsys) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--version"])

    assert exit_info.value.code == 0
    assert capsys.readouterr().out.startswith("devteam ")


def test_importing_the_cli_loads_no_scoring_or_hidden_data_module() -> None:
    # A fresh interpreter, because this test process has already imported other modules.
    script = (
        "import sys\n"
        "import devteam.cli\n"
        "devteam.cli.build_parser()\n"
        "prefixes = ('devteam.scoring', 'devteam.benchmark', 'devteam.evaluation')\n"
        "print([name for name in sys.modules if name.startswith(prefixes)])\n"
    )

    result = subprocess.run(  # noqa: S603 - our own code, not model-written code
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )

    assert result.stdout.strip() == "[]"

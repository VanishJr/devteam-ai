"""`devteam.cli` is an argparse skeleton with one function per subcommand."""

import subprocess
import sys

import pytest

from devteam import cli

SUBCOMMANDS = [
    (["serve"], cli.cmd_serve, "B-20"),
    (["run", "--task", "17"], cli.cmd_run, "B-16"),
    (["eval", "--resume", "sweep-20261221T153000Z-1a2b3c4d"], cli.cmd_eval, "B-18"),
    (["data", "fetch"], cli.cmd_data_fetch, "B-04"),
    (["data", "split"], cli.cmd_data_split, "B-05"),
    (["data", "freeze"], cli.cmd_data_freeze, "B-09"),
    (["preflight"], cli.cmd_preflight, "B-08"),
    (["score", "--sweep", "sweep-20261221T153000Z-1a2b3c4d"], cli.cmd_score, "B-17"),
    (["report", "--sweep", "sweep-20261221T153000Z-1a2b3c4d"], cli.cmd_report, "B-18"),
    (["demo"], cli.cmd_demo, "B-21"),
]


@pytest.mark.parametrize(("argv", "function", "backlog_item"), SUBCOMMANDS)
def test_each_subcommand_has_its_own_function(argv, function, backlog_item) -> None:
    args = cli.build_parser().parse_args(argv)

    assert args.function is function


# Subcommands whose backlog item has landed are no longer stubs.
IMPLEMENTED = {"B-04", "B-05", "B-08", "B-09", "B-16", "B-17", "B-18", "B-20", "B-21"}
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
    for name in ["serve", "run", "eval", "data", "preflight", "score", "report", "demo"]:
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


def test_run_takes_a_task_id_and_defaults_to_single_oneshot() -> None:
    args = cli.build_parser().parse_args(["run", "--task", "17"])

    assert (args.task, args.variant) == (17, "single-oneshot")


@pytest.mark.parametrize("argv", [["run"], ["run", "--task", "seventeen"]])
def test_run_without_a_whole_number_task_id_is_a_usage_error(argv, capsys) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)

    assert exit_info.value.code == 2
    assert "usage: devteam run" in capsys.readouterr().err


def test_devteam_run_loads_its_logic_and_no_scoring_module() -> None:
    # A fresh interpreter. The variant is refused before any setting, task or provider is
    # touched, but only after `cmd_run` has imported the module with the run logic.
    script = (
        "import sys\n"
        "import devteam.cli\n"
        "from devteam.orchestrator.scoring_guard import scoring_modules_in\n"
        "devteam.cli.main(['run', '--variant', 'single-iter', '--task', '1'])\n"
        "print('devteam.orchestrator.launch' in sys.modules, scoring_modules_in(sys.modules))\n"
    )

    result = subprocess.run(  # noqa: S603 - our own code, not model-written code
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )

    assert result.stdout.strip() == "True []"


SWEEP_ID = "sweep-20261221T153000Z-1a2b3c4d"


def test_eval_takes_a_new_sweep_or_a_sweep_to_resume() -> None:
    parse = cli.build_parser().parse_args
    new = parse(
        ["eval", "--list", "dev", "--variants", "single-oneshot", "--repetitions", "3"]
        + ["--seed", "7", "--limit", "5"]
    )
    resumed = parse(["eval", "--resume", SWEEP_ID])

    assert new.limit == 5
    assert (new.list, new.variants, new.repetitions, new.seed, new.official, new.resume) == (
        "dev",
        ["single-oneshot"],
        3,
        7,
        False,
        None,
    )
    assert (resumed.list, resumed.variants, resumed.repetitions, resumed.resume) == (
        None,
        None,
        None,
        SWEEP_ID,
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["eval"],
        ["eval", "--list", "dev", "--resume", SWEEP_ID],
        ["eval", "--list", "no-such-list"],
        ["eval", "--list", "dev", "--repetitions", "0"],
        ["eval", "--list", "dev", "--seed", "-1"],
        ["eval", "--list", "dev", "--limit", "0"],
    ],
)
def test_eval_without_a_list_or_with_bad_options_is_a_usage_error(argv, capsys) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)

    assert exit_info.value.code == 2
    assert "usage: devteam eval" in capsys.readouterr().err


def test_eval_hands_its_options_to_the_runner(monkeypatch) -> None:
    from devteam.evaluation import runner

    seen = {}
    monkeypatch.setattr(runner, "eval_command", lambda **options: seen.update(options) or 0)

    cli.main(["eval", "--list", "dev", "--limit", "5", "--variants", "single-oneshot"])

    assert (seen["task_list"], seen["limit"], seen["variants"]) == ("dev", 5, ["single-oneshot"])


def test_devteam_eval_loads_its_logic_and_no_scoring_module() -> None:
    # A fresh interpreter. The sweep id is refused before any task or provider is touched,
    # but only after `cmd_eval` has imported the module with the sweep logic.
    script = (
        "import sys\n"
        "import devteam.cli\n"
        "from devteam.orchestrator.scoring_guard import scoring_modules_in\n"
        "devteam.cli.main(['eval', '--resume', 'not-a-sweep'])\n"
        "print('devteam.evaluation.runner' in sys.modules, scoring_modules_in(sys.modules))\n"
    )

    result = subprocess.run(  # noqa: S603 - our own code, not model-written code
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )

    assert result.stdout.strip() == "True []"
    assert "is not a sweep id" in result.stderr

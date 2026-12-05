"""`devteam.config.Settings`: typed settings from the environment and `.env` (backlog B-03)."""

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from devteam.config import REPO_ROOT, Settings, SettingsError
from devteam.sandbox.base import SandboxLimits

ENV_EXAMPLE = REPO_ROOT / ".env.example"
# In .env.example for the data and scoring commands; `Settings` must not read them.
HIDDEN_SIDE_VARIABLES = {"DEVTEAM_RAW_DATA_DIR", "DEVTEAM_HIDDEN_DATA_DIR"}


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove every variable `Settings` could read, so a developer's shell cannot leak in."""
    for name in variables_in_env_example():
        monkeypatch.delenv(name, raising=False)


def settings() -> Settings:
    """Settings from the environment only, without the developer's own `.env`."""
    return Settings(_env_file=None)


def variables_in_env_example() -> dict[str, str]:
    """Return every `NAME=value` line of .env.example, commented-out variables included."""
    lines = ENV_EXAMPLE.read_text().splitlines()
    matches = (re.fullmatch(r"(?:# )?([A-Z][A-Z0-9_]*)=(.*)", line) for line in lines)
    return {match.group(1): match.group(2) for match in matches if match}


def variable_of(field_name: str) -> str:
    """Return the environment variable a `Settings` field is read from."""
    alias = Settings.model_fields[field_name].validation_alias
    return alias if isinstance(alias, str) else f"DEVTEAM_{field_name.upper()}"


# --- read from the environment and .env, with types and defaults ---


def test_settings_have_typed_defaults_without_any_variable() -> None:
    loaded = settings()

    assert loaded.provider == "anthropic"
    assert loaded.token_cap_per_run == 30000
    assert loaded.max_sweep_usd == 25.0
    assert loaded.model_planner is None


def test_settings_are_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEVTEAM_PROVIDER", "gemini")
    monkeypatch.setenv("DEVTEAM_TOKEN_CAP_PER_RUN", "12000")
    monkeypatch.setenv("DEVTEAM_SANDBOX_CPUS", "0.5")

    loaded = settings()

    assert loaded.provider == "gemini"
    assert loaded.token_cap_per_run == 12000
    assert loaded.sandbox_cpus == 0.5


def test_settings_are_read_from_a_dotenv_file(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text("DEVTEAM_ITERATION_LIMIT=3\nDEVTEAM_GEMINI_MODEL=\n")

    loaded = Settings(_env_file=dotenv)

    assert loaded.iteration_limit == 3
    assert loaded.gemini_model is None  # an empty value counts as not set


def test_the_default_dotenv_file_is_the_one_in_the_repository_root() -> None:
    assert Settings.model_config["env_file"] == REPO_ROOT / ".env"


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("DEVTEAM_TOKEN_CAP_PER_RUN", "many"),
        ("DEVTEAM_TOKEN_CAP_PER_RUN", "0"),
        ("DEVTEAM_SANDBOX_MEMORY_MB", "-1"),
        ("DEVTEAM_SANDBOX_TIMEOUT_S", "inf"),
        ("DEVTEAM_MAX_SWEEP_USD", "nan"),
        ("DEVTEAM_PROVIDER", "openai"),
    ],
)
def test_a_value_of_the_wrong_type_or_range_is_rejected(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    monkeypatch.setenv(variable, value)

    with pytest.raises(ValidationError):
        settings()


def test_settings_cannot_be_changed_after_loading() -> None:
    loaded = settings()

    with pytest.raises(ValidationError):
        loaded.token_cap_per_run = 1_000_000


# --- a missing API key gives an error that names the variable ---


@pytest.mark.parametrize(
    ("provider", "variable"),
    [("anthropic", "ANTHROPIC_API_KEY"), ("gemini", "GEMINI_API_KEY")],
)
def test_a_missing_api_key_gives_an_error_that_names_the_variable(
    monkeypatch: pytest.MonkeyPatch, provider: str, variable: str
) -> None:
    monkeypatch.setenv("DEVTEAM_PROVIDER", provider)

    with pytest.raises(SettingsError, match=variable):
        settings().api_key()


def test_an_empty_api_key_counts_as_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")

    with pytest.raises(SettingsError, match="ANTHROPIC_API_KEY"):
        settings().api_key()


def test_the_api_key_of_the_chosen_provider_is_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-for-anthropic")
    monkeypatch.setenv("GEMINI_API_KEY", "key-for-gemini")
    monkeypatch.setenv("DEVTEAM_PROVIDER", "gemini")

    assert settings().api_key() == "key-for-gemini"


def test_an_api_key_can_be_passed_by_field_name() -> None:
    loaded = Settings(_env_file=None, anthropic_api_key="key-passed-in-code")

    assert loaded.api_key() == "key-passed-in-code"


def test_an_api_key_is_not_shown_when_settings_are_printed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-that-must-stay-secret")

    loaded = settings()

    assert "key-that-must-stay-secret" not in repr(loaded)
    assert "key-that-must-stay-secret" not in str(loaded.model_dump())


# --- .env.example lists every variable ---


def test_env_example_and_settings_list_the_same_variables() -> None:
    in_example = set(variables_in_env_example())
    in_settings = {variable_of(name) for name in Settings.model_fields}

    assert in_example - in_settings == HIDDEN_SIDE_VARIABLES
    assert in_settings - in_example == set()


def test_env_example_values_are_the_defaults_of_settings() -> None:
    example = variables_in_env_example()
    defaults = settings()

    for name in Settings.model_fields:
        value = example[variable_of(name)]
        if value == "":
            assert getattr(defaults, name) is None, name
        elif name in ("public_data_dir", "state_dir"):
            assert getattr(defaults, name) == REPO_ROOT / value, name
        else:
            assert str(getattr(defaults, name)) in (value, f"{value}.0"), name


# --- no field for the hidden or raw data folders ---


def test_settings_have_no_field_for_the_hidden_or_raw_data_folders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEVTEAM_RAW_DATA_DIR", "data/raw")
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", "data/hidden")

    loaded = settings()

    assert not [name for name in Settings.model_fields if "hidden" in name or "raw" in name]
    assert "data/raw" not in str(loaded.model_dump())
    assert "data/hidden" not in str(loaded.model_dump())


# --- relative paths are resolved from the repository root ---


def test_relative_paths_are_resolved_from_the_repository_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEVTEAM_STATE_DIR", "var/other")

    loaded = settings()

    assert loaded.state_dir == REPO_ROOT / "var" / "other"
    assert loaded.public_data_dir == REPO_ROOT / "data" / "public"


def test_an_absolute_path_is_kept(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(tmp_path))

    assert settings().state_dir == tmp_path


# --- benchmark mode rejects per-role models ---


def test_benchmark_mode_accepts_settings_without_per_role_models() -> None:
    settings().check_benchmark_mode()


@pytest.mark.parametrize("role", ["PLANNER", "CODER", "TESTER"])
def test_benchmark_mode_rejects_a_per_role_model(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    monkeypatch.setenv(f"DEVTEAM_MODEL_{role}", "another-model")

    with pytest.raises(SettingsError, match=f"DEVTEAM_MODEL_{role}"):
        settings().check_benchmark_mode()


# --- sandbox limits ---


def test_default_sandbox_limits_are_those_of_the_sandbox_contract() -> None:
    assert settings().sandbox_limits() == SandboxLimits()


def test_sandbox_limits_are_built_from_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEVTEAM_SANDBOX_TIMEOUT_S", "3")
    monkeypatch.setenv("DEVTEAM_SANDBOX_PIDS", "16")

    limits = settings().sandbox_limits()

    assert limits.timeout_s == 3
    assert limits.pids == 16
    assert limits.memory_mb == 256

"""Runtime settings loaded from the environment.

`Settings` holds the provider, the model, the effort level, the token cap, the iteration
limit, the USD cap per sweep, the sandbox limits and the public data and state folders.
Values come from environment variables and from the `.env` file in the repository root;
`.env.example` lists every variable. Secrets are never stored in code.

There is deliberately no setting for the hidden or raw data folders. Only the scoring
and data modules resolve those, so run-time code has no path to hidden tests. The two
variables may stand in `.env`; `Settings` does not read them.

Any module that needs a setting receives the value as a parameter or reads `Settings`.
Nobody reads `os.environ` directly.

Requirements (docs/requirements.md): N5, N6, N8.
"""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from devteam.sandbox.base import SandboxLimits

# src/devteam/config.py lies two folders below the repository root.
REPO_ROOT = Path(__file__).resolve().parents[2]

API_KEY_VARIABLES = {"anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY"}


class SettingsError(ValueError):
    """A setting is missing or not allowed in the current mode."""


class Settings(BaseSettings):
    """Typed settings. Field `token_cap_per_run` is read from `DEVTEAM_TOKEN_CAP_PER_RUN`.

    An empty value such as `DEVTEAM_GEMINI_MODEL=` counts as not set. Other variables in
    the environment or in `.env` are ignored.
    """

    model_config = SettingsConfigDict(
        env_prefix="DEVTEAM_",
        env_file=REPO_ROOT / ".env",
        env_ignore_empty=True,
        extra="ignore",
        populate_by_name=True,
        frozen=True,
    )

    # --- LLM provider ---
    provider: Literal["anthropic", "gemini"] = "anthropic"
    # The two keys have no DEVTEAM_ prefix: these are the names the providers document.
    anthropic_api_key: SecretStr | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY")
    gemini_api_key: SecretStr | None = Field(default=None, validation_alias="GEMINI_API_KEY")

    # --- Model ---
    model: str = "claude-haiku-5-5"  # benchmark mode: one model for every role and variant
    gemini_model: str | None = None  # used when the provider is gemini (backlog B-30)
    effort: str = "medium"  # one effort level for every call
    # Per-role models. Product mode only; benchmark mode rejects them.
    model_planner: str | None = None
    model_coder: str | None = None
    model_tester: str | None = None

    # --- Budgets per run: identical for every variant ---
    token_cap_per_run: int = Field(default=30000, gt=0)  # input + output, thinking included
    iteration_limit: int = Field(default=10, gt=0)  # largest number of revisions per run
    max_sweep_usd: float = Field(
        default=25, gt=0, allow_inf_nan=False
    )  # a sweep above this refuses to start
    sweep_concurrency: int = Field(default=4, gt=0)  # runs executed at the same time

    # --- Sandbox limits per execution ---
    sandbox_timeout_s: float = Field(default=10, gt=0, allow_inf_nan=False)
    sandbox_memory_mb: int = Field(default=256, gt=0)
    sandbox_cpus: float = Field(default=1, gt=0, allow_inf_nan=False)
    sandbox_pids: int = Field(default=64, gt=0)
    sandbox_scratch_mb: int = Field(default=16, gt=0)
    sandbox_output_mb: int = Field(default=1, gt=0)
    scoring_timeout_s: float = Field(
        default=60, gt=0, allow_inf_nan=False
    )  # one hidden-test suite during scoring

    # --- Local folders. A relative path starts at the repository root. ---
    public_data_dir: Path = Path("data/public")
    state_dir: Path = Path("var")

    @field_validator("public_data_dir", "state_dir")
    @classmethod
    def resolve_from_repo_root(cls, path: Path) -> Path:
        """Make a relative path absolute from the repository root, not the current folder."""
        return path if path.is_absolute() else REPO_ROOT / path

    def api_key(self) -> str:
        """Return the key of the chosen provider, or fail with the name of its variable.

        The key is checked here, when a call needs it, and not when the settings are
        loaded: tests, CI and the scripted LLM run without any key.
        """
        key = self.anthropic_api_key if self.provider == "anthropic" else self.gemini_api_key
        if key is None:
            variable = API_KEY_VARIABLES[self.provider]
            raise SettingsError(
                f"{variable} is not set. Add it to .env (see .env.example); "
                f"the provider is {self.provider!r}."
            )
        return key.get_secret_value()

    def check_benchmark_mode(self) -> None:
        """Fail if a per-role model is set: a benchmark run uses one model for every role."""
        per_role = ["model_planner", "model_coder", "model_tester"]
        found = [f"DEVTEAM_{name.upper()}" for name in per_role if getattr(self, name) is not None]
        if found:
            raise SettingsError(
                f"benchmark mode uses one model for every role; unset {', '.join(found)}"
            )

    def sandbox_limits(self) -> SandboxLimits:
        """Build the limits of one execution of generated code from the settings."""
        return SandboxLimits(
            timeout_s=self.sandbox_timeout_s,
            memory_mb=self.sandbox_memory_mb,
            cpus=self.sandbox_cpus,
            pids=self.sandbox_pids,
            scratch_mb=self.sandbox_scratch_mb,
            output_mb=self.sandbox_output_mb,
        )

"""Validated handoffs between roles, and the result types of an execution.

Defined here now (docs/implementation-plan.md, section 4): the execution types TestCase,
TestResult and ExecutionReport, the public task types FunctionSignature and PublicTask,
and TaskSpec, which validates user input for both the dashboard and the CLI.

Arriving with backlog item B-10: Plan (steps and acceptance criteria), CodeRevision,
TestSuite, ChangeRequest, TestDispute, AcceptanceDecision, and the view of a task that
agents receive, which has no field for a user's held-back acceptance checks.

Every type is immutable and rejects unknown fields. Roles exchange these objects, never
free text.

Requirements (docs/requirements.md): F1, F2, F7, F9.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

# Starting value from the implementation plan, section 4.5. B-10 may change it with a reason.
MAX_SPECIFICATION_CHARS = 4000
# A TestResult keeps at most this many characters of an exception message.
MAX_MESSAGE_CHARS = 2000

TestOutcome = Literal["pass", "fail", "error", "timeout", "not_run"]
EndReason = Literal["completed", "timeout", "out_of_memory", "output_limit", "crashed"]


class FrozenModel(BaseModel):
    """Base of every contract type: immutable, and unknown fields are an error.

    `frozen` stops a field from being assigned again. It does not stop code from changing
    a list in place, so treat list fields as read-only.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")


class TestCase(FrozenModel):
    """One test that the sandbox runs after the code is loaded."""

    __test__ = False  # the name starts with "Test": tell pytest this is not a test class

    test_id: str = Field(min_length=1)  # unique inside one execution
    source: str  # Python statements run after the code is loaded
    # If set, the test passes only if its stdout ends with this line.
    expect_final_line: str | None = None


class TestResult(FrozenModel):
    """How one test ended."""

    __test__ = False  # see TestCase

    test_id: str = Field(min_length=1)
    outcome: TestOutcome  # fail = AssertionError, error = any other exception
    message: str  # exception type and text, cut to MAX_MESSAGE_CHARS
    stdout: str
    truncated: bool  # output was cut at the output limit
    duration_s: float = Field(ge=0, allow_inf_nan=False)

    @field_validator("message")
    @classmethod
    def cut_message(cls, message: str) -> str:
        """Cut a long message here, so that every sandbox applies the same limit."""
        return message[:MAX_MESSAGE_CHARS]


class ExecutionReport(FrozenModel):
    """Result of one execution: one test suite run against one code revision."""

    load_error: str | None  # the code itself did not load (syntax error, import ...)
    results: list[TestResult]  # one per TestCase, in order
    end_reason: EndReason
    duration_s: float = Field(ge=0, allow_inf_nan=False)
    image: str  # sandbox image tag and digest


class FunctionSignature(FrozenModel):
    """Name and parameters of the function a task asks for."""

    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    parameters: list[str]  # as written in the def line, defaults included: ["s", "n=2"]


class PublicTask(FrozenModel):
    """The part of a benchmark task that agents may see.

    There is no field that could hold tests or a solution, and unknown fields are
    rejected, so a hidden record cannot be loaded as a PublicTask by mistake.
    """

    task_id: int
    text: str = Field(min_length=1)
    signature: FunctionSignature | None  # None only in the fallback mode of B-05


class TaskSpec(FrozenModel):
    """A task as the user submits it through the dashboard or the CLI."""

    # Leading and trailing whitespace is removed before the length is checked.
    specification: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_SPECIFICATION_CHARS),
    ]
    signature: FunctionSignature | None = None
    visible_examples: list[str] = Field(default_factory=list)  # shown to agents
    held_back_checks: list[str] = Field(default_factory=list)  # never shown to agents

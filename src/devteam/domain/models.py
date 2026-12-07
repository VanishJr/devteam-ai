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

import ast
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    field_validator,
    model_validator,
)

# Limits of task intake. The specification limit is the starting value of the
# implementation plan, section 4.5. Visible examples go into every prompt and count against
# the token cap, so they are kept short. Held-back checks never reach a prompt; their limit
# only keeps one form submission small.
MAX_SPECIFICATION_CHARS = 4000
MAX_VISIBLE_EXAMPLES = 10
MAX_EXAMPLE_CHARS = 500
MAX_HELD_BACK_CHECKS = 10
MAX_CHECK_CHARS = 1000
# Limits of a function signature, which goes into every prompt. A parameter of this length
# cannot nest deep enough to overflow the parser.
MAX_NAME_CHARS = 100
MAX_PARAMETERS = 20
MAX_PARAMETER_CHARS = 200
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


def _def_line_arguments(name: str, parameters: str) -> ast.arguments:
    """Parse `def name(parameters): pass` and return its parameters. Nothing is run.

    Raises ValueError unless the text is one function whose whole body is the `pass` at
    the end of the line. Anything else means the parameters closed the bracket themselves
    and added code, a return annotation, a comment or a second line.
    """
    line = f"def {name}({parameters}): pass"
    try:
        statements = ast.parse(line).body
    except (SyntaxError, RecursionError, MemoryError) as error:
        raise ValueError(f"not a valid def line: {line!r}") from error
    function = statements[0]  # the line starts with "def", so this is the function
    body = function.body[0]
    ends_the_line = (body.lineno, body.end_col_offset) == (1, len(line.encode("utf-8")))
    only_pass = len(function.body) == 1 and isinstance(body, ast.Pass) and ends_the_line
    if len(statements) != 1 or function.returns is not None or not only_pass:
        raise ValueError(f"the parameters contain more than parameters: {line!r}")
    return function.args


def _argument_names(arguments: ast.arguments) -> list[str]:
    """Return the name of every parameter, in the order of the def line."""
    named = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
    starred = [arg for arg in (arguments.vararg, arguments.kwarg) if arg is not None]
    return [arg.arg for arg in (*named, *starred)]


class FunctionSignature(FrozenModel):
    """Name and parameters of the function a task asks for.

    Together they must form a valid `def` line: the name is no Python keyword, each item
    of `parameters` is exactly one parameter (or a bare `*` or `/`), and no parameter name
    appears twice. The line is only parsed, never run.
    """

    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$", max_length=MAX_NAME_CHARS)
    # As written in the def line, defaults included: ["s", "n=2"].
    parameters: list[Annotated[str, Field(max_length=MAX_PARAMETER_CHARS)]] = Field(
        max_length=MAX_PARAMETERS
    )

    @model_validator(mode="after")
    def form_a_def_line(self) -> Self:
        """Reject a name or parameters that do not make one valid `def` line."""
        for item in self.parameters:
            if item.strip() in ("*", "/"):
                continue
            arguments = _def_line_arguments("f", item)
            split = arguments.posonlyargs or arguments.kwonlyargs or item.rstrip().endswith(",")
            if len(_argument_names(arguments)) != 1 or split:
                raise ValueError(f"not exactly one parameter: {item!r}")
        names = _argument_names(_def_line_arguments(self.name, ", ".join(self.parameters)))
        if len(set(names)) != len(names):
            raise ValueError("a parameter name appears twice")
        if "__debug__" in (self.name, *names):
            raise ValueError("__debug__ cannot be the name of a function or a parameter")
        return self


class PublicTask(FrozenModel):
    """The part of a benchmark task that agents may see.

    There is no field that could hold tests or a solution, and unknown fields are
    rejected, so a hidden record cannot be loaded as a PublicTask by mistake.
    """

    task_id: StrictInt = Field(ge=1)  # strict: "17" and True are refused, JSON numbers pass
    text: str = Field(min_length=1)
    signature: FunctionSignature | None  # None only in the fallback mode of B-05


def _not_blank(text: str) -> str:
    """Refuse text that is empty or only whitespace. The text itself is not changed."""
    if not text.strip():
        raise ValueError("must contain more than whitespace")
    return text


def _has_a_letter_or_digit(text: str) -> str:
    """Refuse text without a single letter or digit, such as invisible characters only."""
    if not any(char.isalnum() for char in text):
        raise ValueError("must contain at least one letter or digit")
    return text


# Text that must say something. Unlike `strip_whitespace`, the content is kept as it is,
# so the indentation of code stays intact.
NonBlank = Annotated[str, AfterValidator(_not_blank)]


class TaskSpec(FrozenModel):
    """A task as the user submits it through the dashboard or the CLI.

    The dashboard and the CLI both build this type, so they share every check here.
    """

    # Leading and trailing whitespace is removed before the length is checked.
    specification: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_SPECIFICATION_CHARS),
        AfterValidator(_has_a_letter_or_digit),
    ]
    signature: FunctionSignature | None = None
    # Shown to agents.
    visible_examples: list[Annotated[NonBlank, Field(max_length=MAX_EXAMPLE_CHARS)]] = Field(
        default_factory=list, max_length=MAX_VISIBLE_EXAMPLES
    )
    # Never shown to agents.
    held_back_checks: list[Annotated[NonBlank, Field(max_length=MAX_CHECK_CHARS)]] = Field(
        default_factory=list, max_length=MAX_HELD_BACK_CHECKS
    )

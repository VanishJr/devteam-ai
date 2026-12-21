"""Event types written to the append-only log.

One event per step of a run: task submitted, plan created, revision created, tests
created, execution finished, load checked, change requested, test disputed, dispute
settled, run ready for review, run failed, run budget-exhausted, changes requested by
human, run approved, run exported, run resumed, attempt started from a checkpoint.

Each event type is its own class, so the content of every event is checked before it is
written: a stored event can never be corrected. The IDs sit in `EventIds`, the content in
the fields of the class.

The current state of a run is always derived by replaying its events. There is no
"interrupted" event: a killed process cannot write one. An interrupted run is a run whose
log has no final event.

This module knows nothing about the database. `RunEvent.log_arguments` returns the
arguments of `EventLog.append` in `devteam.storage.event_log`, and `read_event` turns a
stored event back into its class:

    stored = log.append(**event.log_arguments())
    assert read_event(stored) == event

An artifact (code, a test suite, an execution report) is stored on its own and named in
the event by its hash. A model-written artifact also names the LLM call that produced it,
so the link between them is covered by the hash chain.

Requirements (docs/requirements.md): F9, F13, N3.
"""

from typing import Annotated, Any, ClassVar, Literal, Protocol, Self

from pydantic import Field, Strict, StrictBool, StrictInt, StrictStr, model_validator

from devteam.domain.models import (
    AcceptanceDecision,
    ChangeRequest,
    FrozenModel,
    NonBlank,
    Plan,
    TestDispute,
)

# The ID columns of the event log hold text. A number is refused, not converted, so an
# MBPP task ID is passed as "17", never as 17.
Id = Annotated[NonBlank, Strict()]
# The position of an event in the log (its `seq`), and the number of a revision.
Seq = Annotated[StrictInt, Field(ge=1)]
RevisionNumber = Annotated[StrictInt, Field(ge=1)]
# The SHA-256 under which the artifact store keeps an artifact.
ArtifactHash = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
# The id of an entry in the LLM call log.
LlmCallId = Annotated[StrictStr, Field(min_length=1)]
# Who waits at the end of a run: the values of `orchestrator.state_machine.Mode`.
RunMode = Literal["product", "benchmark"]
# The five variants of `orchestrator.configs.VARIANTS` (docs/protocol.md, section 3).
VariantName = Literal["single-oneshot", "single-iter", "team-notester", "team-noplanner", "team"]


class EventIds(FrozenModel):
    """Where an event belongs. Every event of an attempt carries the same IDs.

    A retry is a new attempt: its events also name the attempt it came from and the
    event (by `seq`) it started from. The two are set together or not at all.
    """

    project_id: Id
    task_id: Id
    attempt_id: Id
    run_id: Id
    parent_attempt_id: Id | None = None
    retry_from_seq: Seq | None = None

    @property
    def is_retry(self) -> bool:
        """Say whether these are the IDs of an attempt started from a checkpoint."""
        return self.parent_attempt_id is not None

    @model_validator(mode="after")
    def retry_ids_together(self) -> Self:
        """Reject half of a retry: a parent attempt without the event, or the reverse."""
        if (self.parent_attempt_id is None) != (self.retry_from_seq is None):
            raise ValueError("parent_attempt_id and retry_from_seq are set together or not at all")
        if self.parent_attempt_id == self.attempt_id:
            raise ValueError("an attempt cannot be its own parent")
        return self


class StoredEvent(Protocol):
    """What `read_event` needs of a stored event. `storage.event_log.Event` has it."""

    event_type: str
    payload: dict[str, Any]
    project_id: str | None
    task_id: str | None
    attempt_id: str | None
    parent_attempt_id: str | None
    run_id: str | None
    retry_from_seq: int | None


class RunEvent(FrozenModel):
    """Base of every event type: the IDs, plus the fields of the subclass as payload."""

    event_type: ClassVar[str]
    ids: EventIds

    def log_arguments(self) -> dict[str, Any]:
        """Return the arguments of `EventLog.append` for this event."""
        return {
            "event_type": self.event_type,
            "payload": self.model_dump(mode="json", exclude={"ids"}),
            **self.ids.model_dump(),
        }


class TaskSubmitted(RunEvent):
    """A run starts on a submitted task. A retry starts with AttemptStarted instead.

    A run of a sweep also names its sweep and its repetition, so that the run can be
    matched to its entry in the sweep manifest (task, variant, repetition) from the event
    log alone. The two are set together or not at all, only in benchmark mode, and the
    sweep is the project of the run.

    `start` is the start number of the run: which fresh start of that manifest entry it
    belongs to. It is None for the first start and 2 for the start that replaces a voided
    run (docs/protocol.md, section 10), and it is set only for a run of a sweep. Starting
    an interrupted run again does not change it: runs of one entry with the same `start`
    share their answers in the call log, and a run with a higher `start` began fresh.
    Read it as `start or 1` to compare the starts of an entry.

    The three fields are optional: events stored before they existed stay valid. Each
    goes into the payload only when it is set, so a run outside a sweep and a first start
    store the same payload as before.
    """

    event_type = "task_submitted"
    task_hash: ArtifactHash  # the task as submitted (TaskSpec or PublicTask), as JSON
    variant: VariantName
    mode: RunMode
    sweep_id: Id | None = None
    repetition: Annotated[StrictInt, Field(ge=1)] | None = None
    start: Annotated[StrictInt, Field(ge=2)] | None = None

    @model_validator(mode="after")
    def not_a_retry(self) -> Self:
        """Reject retry IDs: a retry is not a new submission."""
        if self.ids.is_retry:
            raise ValueError("a retry starts with attempt_started, not task_submitted")
        return self

    @model_validator(mode="after")
    def sweep_fields_fit(self) -> Self:
        """Require both sweep fields or neither, a benchmark run, and the sweep as project.

        A start number is allowed only with them.
        """
        if (self.sweep_id is None) != (self.repetition is None):
            raise ValueError("sweep_id and repetition are set together or not at all")
        if self.start is not None and self.sweep_id is None:
            raise ValueError("start is set only for a run of a sweep")
        if self.sweep_id is not None:
            if self.mode != "benchmark":
                raise ValueError("a run of a sweep is a benchmark run")
            if self.ids.project_id != self.sweep_id:
                raise ValueError("the project of a run of a sweep is its sweep")
        return self

    def log_arguments(self) -> dict[str, Any]:
        """Return the arguments of `EventLog.append`; the sweep fields only if they are set."""
        arguments = super().log_arguments()
        for name in ("sweep_id", "repetition", "start"):
            if getattr(self, name) is None:
                del arguments["payload"][name]
        return arguments


class AttemptStarted(RunEvent):
    """A retry: a new attempt starts from a checkpoint of an earlier one."""

    event_type = "attempt_started"
    variant: VariantName
    mode: RunMode

    @model_validator(mode="after")
    def is_a_retry(self) -> Self:
        """Require the parent attempt and the event the retry starts from."""
        if not self.ids.is_retry:
            raise ValueError("a retry needs parent_attempt_id and retry_from_seq")
        return self


class PlanCreated(RunEvent):
    """The planner wrote the plan."""

    event_type = "plan_created"
    plan: Plan
    llm_call_id: LlmCallId


class RevisionCreated(RunEvent):
    """The code author wrote a revision. Revision 1 is the first of the run.

    `tokens_used` is the running total of the run's ledger (input plus output tokens of
    every call so far) at the moment the revision was saved. The call log can confirm it
    through `llm_call_id`.
    """

    event_type = "revision_created"
    revision: RevisionNumber
    code_hash: ArtifactHash
    llm_call_id: LlmCallId
    tokens_used: Annotated[StrictInt, Field(ge=0)]


class TestsCreated(RunEvent):
    """The test author wrote the test suite."""

    __test__ = False  # the name starts with "Test": tell pytest this is not a test class

    event_type = "tests_created"
    tests_hash: ArtifactHash  # the TestSuite, as JSON
    llm_call_id: LlmCallId


class ExecutionFinished(RunEvent):
    """The sandbox ran a test suite against a revision."""

    event_type = "execution_finished"
    revision: RevisionNumber
    tests_hash: ArtifactHash
    report_hash: ArtifactHash  # the ExecutionReport, as JSON
    all_passed: StrictBool


class LoadChecked(RunEvent):
    """The sandbox loaded a revision without any test, for example in `single-oneshot`.

    This is not a test result: with no test, "all passed" would claim a success nobody
    checked. The event moves no run to another state; it records whether the code loads,
    and the report holds the load error if it did not.
    """

    event_type = "load_checked"
    revision: RevisionNumber
    report_hash: ArtifactHash  # the ExecutionReport with no test results, as JSON
    loaded: StrictBool  # the report has no load error


class ChangeRequested(RunEvent):
    """The test author wrote a change request from the execution report."""

    event_type = "change_requested"
    change_request: ChangeRequest
    llm_call_id: LlmCallId


class TestDisputed(RunEvent):
    """The code author flagged a test as contradicting the task."""

    __test__ = False  # see TestsCreated

    event_type = "test_disputed"
    dispute: TestDispute
    llm_call_id: LlmCallId


class DisputeSettled(RunEvent):
    """The test author derived the flagged test again, without the code.

    The test is kept, or it is changed and a new suite replaces the old one. Either way
    one model call was made.
    """

    event_type = "dispute_settled"
    test_id: str = Field(min_length=1)
    outcome: Literal["kept", "changed"]
    llm_call_id: LlmCallId
    tests_hash: ArtifactHash | None = None  # the new suite; set only if the test changed

    @model_validator(mode="after")
    def new_suite_only_if_changed(self) -> Self:
        """Require a new suite for a changed test and refuse one for a kept test."""
        if (self.outcome == "changed") != (self.tests_hash is not None):
            raise ValueError("tests_hash is set if and only if the test changed")
        return self


class RunReadyForReview(RunEvent):
    """Every agent test passes, or `single-oneshot` wrote its revision."""

    event_type = "run_ready_for_review"
    revision: RevisionNumber


class RunFailed(RunEvent):
    """The run ended without a result: iteration limit, or output still malformed."""

    event_type = "run_failed"
    reason: Literal["iteration_limit", "malformed_output"]


class RunBudgetExhausted(RunEvent):
    """The token cap was reached. The last complete revision, if there is one, is final."""

    event_type = "run_budget_exhausted"
    final_revision: RevisionNumber | None


class ChangesRequestedByHuman(RunEvent):
    """The human reviewed the run and sent it back to the code author."""

    event_type = "changes_requested_by_human"
    decision: AcceptanceDecision

    @model_validator(mode="after")
    def not_approved(self) -> Self:
        """Require a decision that does not approve."""
        if self.decision.approved:
            raise ValueError("a change request carries a decision that does not approve")
        return self


class RunApproved(RunEvent):
    """The human approved a revision, with the reason."""

    event_type = "run_approved"
    decision: AcceptanceDecision

    @model_validator(mode="after")
    def approved(self) -> Self:
        """Require a decision that approves."""
        if not self.decision.approved:
            raise ValueError("an approval carries a decision that approves")
        return self


class RunExported(RunEvent):
    """The export bundle of an approved revision was written."""

    event_type = "run_exported"
    revision: RevisionNumber
    bundle_hash: ArtifactHash


class RunResumed(RunEvent):
    """An interrupted run continues after its last completed event."""

    event_type = "run_resumed"
    after_seq: Seq


# Every event type, by the name stored in the log.
EVENT_TYPES: dict[str, type[RunEvent]] = {
    cls.event_type: cls
    for cls in (
        TaskSubmitted,
        AttemptStarted,
        PlanCreated,
        RevisionCreated,
        TestsCreated,
        ExecutionFinished,
        LoadChecked,
        ChangeRequested,
        TestDisputed,
        DisputeSettled,
        RunReadyForReview,
        RunFailed,
        RunBudgetExhausted,
        ChangesRequestedByHuman,
        RunApproved,
        RunExported,
        RunResumed,
    )
}


def read_event(stored: StoredEvent) -> RunEvent:
    """Turn a stored event back into its class, checking it again on the way.

    Raises ValueError for an unknown event type or a payload that holds IDs, and
    ValidationError for content or IDs that do not fit the type.
    """
    if stored.event_type not in EVENT_TYPES:
        raise ValueError(f"unknown event type {stored.event_type!r}")
    if "ids" in stored.payload:
        raise ValueError("the IDs of an event are columns of the log, not part of its payload")
    ids = EventIds(**{name: getattr(stored, name) for name in EventIds.model_fields})
    return EVENT_TYPES[stored.event_type](ids=ids, **stored.payload)

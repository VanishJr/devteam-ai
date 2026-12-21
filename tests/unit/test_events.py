"""Tests for devteam.domain.events: the event types of a run and their IDs (B-10)."""

import subprocess
import sys
from typing import get_args

import pytest
from pydantic import ValidationError

from devteam.domain.events import (
    EVENT_TYPES,
    AttemptStarted,
    ChangeRequested,
    ChangesRequestedByHuman,
    DisputeSettled,
    EventIds,
    ExecutionFinished,
    LoadChecked,
    PlanCreated,
    RevisionCreated,
    RunApproved,
    RunBudgetExhausted,
    RunEvent,
    RunExported,
    RunFailed,
    RunMode,
    RunReadyForReview,
    RunResumed,
    TaskSubmitted,
    TestDisputed,
    TestsCreated,
    VariantName,
    read_event,
)
from devteam.domain.models import AcceptanceDecision, ChangeRequest, Plan, TestDispute
from devteam.orchestrator.configs import VARIANTS
from devteam.orchestrator.state_machine import Mode
from devteam.storage import db
from devteam.storage.artifacts import content_hash
from devteam.storage.event_log import EventLog

ID_FIELDS = ("project_id", "task_id", "attempt_id", "run_id")
IDS = EventIds(project_id="project-1", task_id="17", attempt_id="attempt-1", run_id="run-1")
RETRY_IDS = EventIds(
    project_id="project-1",
    task_id="17",
    attempt_id="attempt-2",
    run_id="run-2",
    parent_attempt_id="attempt-1",
    retry_from_seq=3,
)
CODE_HASH = content_hash(b"def add(a, b):\n    return a + b\n")
TESTS_HASH = content_hash(b'{"tests": []}')
OTHER_HASH = content_hash(b"something else")
APPROVE = AcceptanceDecision(approved=True, revision=2, reason="All checks pass.")
SEND_BACK = AcceptanceDecision(approved=False, revision=1, reason="Handle negative numbers.")


def one_event_of_each_type() -> list[RunEvent]:
    """Return one valid event of every type, in the order a run could write them."""
    return [
        TaskSubmitted(ids=IDS, task_hash=OTHER_HASH, variant="team", mode="product"),
        PlanCreated(
            ids=IDS,
            plan=Plan(steps=["Add a and b."], acceptance_criteria=["add(1, 2) == 3"]),
            llm_call_id="call-1",
        ),
        RevisionCreated(
            ids=IDS, revision=1, code_hash=CODE_HASH, llm_call_id="call-2", tokens_used=1200
        ),
        TestsCreated(ids=IDS, tests_hash=TESTS_HASH, llm_call_id="call-3"),
        ExecutionFinished(
            ids=IDS, revision=1, tests_hash=TESTS_HASH, report_hash=OTHER_HASH, all_passed=False
        ),
        LoadChecked(ids=IDS, revision=1, report_hash=OTHER_HASH, loaded=True),
        ChangeRequested(
            ids=IDS,
            change_request=ChangeRequest(failed_tests=[], what_to_change="Fix the syntax."),
            llm_call_id="call-4",
        ),
        TestDisputed(
            ids=IDS,
            dispute=TestDispute(test_id="t1", reason="The task allows negative numbers."),
            llm_call_id="call-5",
        ),
        DisputeSettled(
            ids=IDS, test_id="t1", outcome="changed", llm_call_id="call-6", tests_hash=TESTS_HASH
        ),
        RunReadyForReview(ids=IDS, revision=1),
        ChangesRequestedByHuman(ids=IDS, decision=SEND_BACK),
        RunApproved(ids=IDS, decision=APPROVE),
        RunExported(ids=IDS, revision=2, bundle_hash=OTHER_HASH),
        RunFailed(ids=IDS, reason="iteration_limit"),
        RunBudgetExhausted(ids=IDS, final_revision=None),
        RunResumed(ids=IDS, after_seq=4),
        AttemptStarted(ids=RETRY_IDS, variant="team", mode="product"),
    ]


EVENTS = one_event_of_each_type()


@pytest.fixture
def log(tmp_path):
    connection = db.connect(tmp_path / "devteam.db")
    db.migrate(connection)
    yield EventLog(connection, clock=lambda: "2026-12-07T12:00:00.000000+00:00")
    connection.close()


# --- Every event carries the IDs of its project, task, attempt, parent attempt and run ---


def test_the_samples_cover_every_event_type() -> None:
    assert sorted(type(event).event_type for event in EVENTS) == sorted(EVENT_TYPES)


def test_every_event_type_is_registered_under_its_own_name() -> None:
    assert set(EVENT_TYPES.values()) == set(RunEvent.__subclasses__())
    assert all(name == cls.event_type for name, cls in EVENT_TYPES.items())


@pytest.mark.parametrize("event", EVENTS, ids=lambda event: event.event_type)
def test_every_event_carries_the_ids_of_its_project_task_attempt_and_run(
    event: RunEvent,
) -> None:
    arguments = event.log_arguments()

    for name in (*ID_FIELDS, "parent_attempt_id", "retry_from_seq"):
        assert arguments[name] == getattr(event.ids, name)
    assert not set(arguments["payload"]) & set(EventIds.model_fields)


@pytest.mark.parametrize("missing", ID_FIELDS)
def test_an_event_without_one_of_the_four_ids_is_rejected(missing: str) -> None:
    ids = {name: "x" for name in ID_FIELDS}
    del ids[missing]

    with pytest.raises(ValidationError):
        EventIds(**ids)


@pytest.mark.parametrize("value", [17, "", " \n", None, b"17"])
def test_an_id_must_be_a_non_empty_string(value: object) -> None:
    with pytest.raises(ValidationError):
        EventIds(project_id="p", task_id=value, attempt_id="a", run_id="r")


# --- ... and, for a retry, the event it started from ---


def test_a_retry_carries_its_parent_attempt_and_the_event_it_started_from() -> None:
    retry = AttemptStarted(ids=RETRY_IDS, variant="team", mode="product")
    later = RevisionCreated(
        ids=RETRY_IDS, revision=1, code_hash=CODE_HASH, llm_call_id="c", tokens_used=0
    )

    for event in (retry, later):
        assert event.log_arguments()["parent_attempt_id"] == "attempt-1"
        assert event.log_arguments()["retry_from_seq"] == 3


@pytest.mark.parametrize(
    "retry_ids",
    [
        {"parent_attempt_id": "attempt-1"},  # no event to start from
        {"retry_from_seq": 3},  # no parent attempt
        {"parent_attempt_id": "attempt-1", "retry_from_seq": 0},  # no such seq
        {"parent_attempt_id": "attempt-1", "retry_from_seq": "3"},  # a seq is a number
        {"parent_attempt_id": "attempt-1", "retry_from_seq": True},
        {"parent_attempt_id": "attempt-2", "retry_from_seq": 3},  # its own parent
    ],
)
def test_a_half_or_wrong_retry_is_rejected(retry_ids: dict) -> None:
    with pytest.raises(ValidationError):
        EventIds(project_id="p", task_id="t", attempt_id="attempt-2", run_id="r", **retry_ids)


def test_a_retry_starts_with_attempt_started_and_never_with_task_submitted() -> None:
    with pytest.raises(ValidationError):
        AttemptStarted(ids=IDS, variant="team", mode="product")
    with pytest.raises(ValidationError):
        TaskSubmitted(ids=RETRY_IDS, task_hash=OTHER_HASH, variant="team", mode="product")


# --- events and the event log ---


def test_every_event_goes_into_the_event_log_and_comes_back_unchanged(log) -> None:
    for event in EVENTS:
        log.append(**event.log_arguments())

    assert [read_event(stored) for stored in log.read_all()] == EVENTS
    assert log.verify().ok


def test_revision_created_names_its_artifact_and_llm_call_under_the_hash_chain(log) -> None:
    event = RevisionCreated(
        ids=IDS, revision=1, code_hash=CODE_HASH, llm_call_id="call-2", tokens_used=1200
    )

    stored = log.append(**event.log_arguments())

    assert stored.payload == {
        "revision": 1,
        "code_hash": CODE_HASH,
        "llm_call_id": "call-2",
        "tokens_used": 1200,
    }
    with pytest.raises(ValidationError):
        RevisionCreated(ids=IDS, revision=1, code_hash=CODE_HASH, llm_call_id="", tokens_used=0)
    with pytest.raises(ValidationError):
        RevisionCreated(ids=IDS, revision=1, code_hash="abc", llm_call_id="c", tokens_used=0)


@pytest.mark.parametrize("tokens_used", [None, -1, "1200", True, 1200.0])
def test_revision_created_records_the_running_token_total(tokens_used: object) -> None:
    fields = {"ids": IDS, "revision": 1, "code_hash": CODE_HASH, "llm_call_id": "call-2"}

    assert RevisionCreated(**fields, tokens_used=0).tokens_used == 0
    with pytest.raises(ValidationError):
        RevisionCreated(**fields)  # the total is required
    with pytest.raises(ValidationError):
        RevisionCreated(**fields, tokens_used=tokens_used)


def test_read_event_rejects_an_unknown_type_and_content_that_does_not_fit(log) -> None:
    unknown = log.append("test_changed", {}, **IDS.model_dump())
    bad_payload = log.append("run_failed", {"reason": "bored"}, **IDS.model_dump())
    no_ids = log.append("run_failed", {"reason": "iteration_limit"}, run_id="run-1")
    ids_in_payload = log.append("run_resumed", {"after_seq": 1, "ids": {}}, **IDS.model_dump())

    with pytest.raises(ValueError, match="unknown event type"):
        read_event(unknown)
    for stored in (bad_payload, no_ids):
        with pytest.raises(ValidationError):
            read_event(stored)
    with pytest.raises(ValueError, match="payload"):
        read_event(ids_in_payload)


# --- rules of single event types ---


def test_dispute_settled_has_a_new_suite_exactly_when_the_test_changed() -> None:
    kept = DisputeSettled(ids=IDS, test_id="t1", outcome="kept", llm_call_id="call-6")

    assert kept.tests_hash is None
    with pytest.raises(ValidationError):
        DisputeSettled(ids=IDS, test_id="t1", outcome="changed", llm_call_id="call-6")
    with pytest.raises(ValidationError):
        DisputeSettled(
            ids=IDS, test_id="t1", outcome="kept", llm_call_id="call-6", tests_hash=TESTS_HASH
        )


def test_review_events_carry_a_decision_that_matches_them() -> None:
    with pytest.raises(ValidationError):
        RunApproved(ids=IDS, decision=SEND_BACK)
    with pytest.raises(ValidationError):
        ChangesRequestedByHuman(ids=IDS, decision=APPROVE)


def test_load_checked_records_a_load_without_claiming_any_test_passed() -> None:
    failed = LoadChecked(ids=IDS, revision=1, report_hash=OTHER_HASH, loaded=False)

    assert failed.log_arguments()["payload"] == {
        "revision": 1,
        "report_hash": OTHER_HASH,
        "loaded": False,
    }
    assert not {"tests_hash", "all_passed"} & set(LoadChecked.model_fields)
    for loaded in ("yes", 1, None):
        with pytest.raises(ValidationError):
            LoadChecked(ids=IDS, revision=1, report_hash=OTHER_HASH, loaded=loaded)
    with pytest.raises(ValidationError):
        LoadChecked(ids=IDS, revision=1, loaded=True)  # the report is required


@pytest.mark.parametrize("revision", ["1", True, 0, 1.0])
def test_a_revision_number_is_a_positive_integer(revision: object) -> None:
    with pytest.raises(ValidationError):
        RunReadyForReview(ids=IDS, revision=revision)


def test_run_mode_has_the_values_of_the_state_machine() -> None:
    assert set(get_args(RunMode)) == {mode.value for mode in Mode}


def test_variant_names_are_the_five_variants_of_the_engine() -> None:
    assert list(get_args(VariantName)) == list(VARIANTS)

    with pytest.raises(ValidationError):
        TaskSubmitted(ids=IDS, task_hash=OTHER_HASH, variant="Team ", mode="product")


# --- task_submitted of a run of a sweep (B-18) ---

SWEEP_IDS = EventIds(project_id="sweep-1", task_id="17", attempt_id="attempt-1", run_id="run-1")
OLD_PAYLOAD = {"task_hash": OTHER_HASH, "variant": "single-oneshot", "mode": "benchmark"}


def test_task_submitted_of_a_run_of_a_sweep_names_its_sweep_and_repetition(log) -> None:
    event = TaskSubmitted(ids=SWEEP_IDS, **OLD_PAYLOAD, sweep_id="sweep-1", repetition=2)

    stored = log.append(**event.log_arguments())

    assert stored.payload == {**OLD_PAYLOAD, "sweep_id": "sweep-1", "repetition": 2}
    assert event.start is None  # a first start stores what it stored before the start number
    assert read_event(stored) == event
    assert log.verify().ok


def test_task_submitted_outside_a_sweep_stores_the_payload_it_stored_before(log) -> None:
    event = TaskSubmitted(ids=IDS, **OLD_PAYLOAD)

    stored = log.append(**event.log_arguments())

    assert stored.payload == OLD_PAYLOAD
    assert (event.sweep_id, event.repetition, event.start) == (None, None, None)


def test_a_task_submitted_stored_before_the_sweep_fields_existed_stays_valid(log) -> None:
    # Written as the log stored it before B-18, not through the event class.
    old = log.append("task_submitted", OLD_PAYLOAD, **IDS.model_dump())
    log.append(**RunReadyForReview(ids=IDS, revision=1).log_arguments())

    event = read_event(old)

    assert isinstance(event, TaskSubmitted)
    assert (event.sweep_id, event.repetition) == (None, None)
    assert event.log_arguments()["payload"] == old.payload  # written again, it is the same
    assert log.verify().ok


@pytest.mark.parametrize(
    ("ids", "mode", "sweep_fields"),
    [
        (SWEEP_IDS, "benchmark", {"sweep_id": "sweep-1"}),  # no repetition
        (SWEEP_IDS, "benchmark", {"repetition": 1}),  # no sweep
        (SWEEP_IDS, "product", {"sweep_id": "sweep-1", "repetition": 1}),
        (IDS, "benchmark", {"sweep_id": "sweep-1", "repetition": 1}),  # project is not the sweep
        (SWEEP_IDS, "benchmark", {"sweep_id": "sweep-1", "repetition": 0}),
        (SWEEP_IDS, "benchmark", {"sweep_id": "sweep-1", "repetition": True}),
        (SWEEP_IDS, "benchmark", {"sweep_id": "sweep-1", "repetition": "1"}),
        (SWEEP_IDS, "benchmark", {"sweep_id": "sweep-1", "repetition": 1.0}),
    ],
)
def test_the_sweep_fields_come_together_in_benchmark_mode_with_the_sweep_as_project(
    ids: EventIds, mode: str, sweep_fields: dict
) -> None:
    with pytest.raises(ValidationError):
        TaskSubmitted(
            ids=ids, task_hash=OTHER_HASH, variant="single-oneshot", mode=mode, **sweep_fields
        )


def test_task_submitted_of_a_run_of_a_sweep_names_its_start_number(log) -> None:
    event = TaskSubmitted(ids=SWEEP_IDS, **OLD_PAYLOAD, sweep_id="sweep-1", repetition=2, start=2)

    stored = log.append(**event.log_arguments())

    assert stored.payload == {**OLD_PAYLOAD, "sweep_id": "sweep-1", "repetition": 2, "start": 2}
    assert read_event(stored) == event
    assert log.verify().ok


@pytest.mark.parametrize(
    ("ids", "fields"),
    [
        (IDS, {"start": 2}),  # not a run of a sweep
        (SWEEP_IDS, {"sweep_id": "sweep-1", "repetition": 1, "start": 1}),  # stored as none
        (SWEEP_IDS, {"sweep_id": "sweep-1", "repetition": 1, "start": 0}),
        (SWEEP_IDS, {"sweep_id": "sweep-1", "repetition": 1, "start": True}),
        (SWEEP_IDS, {"sweep_id": "sweep-1", "repetition": 1, "start": "2"}),
        (SWEEP_IDS, {"sweep_id": "sweep-1", "repetition": 1, "start": 2.0}),
    ],
)
def test_a_stored_start_number_is_an_int_from_2_on_of_a_run_of_a_sweep(
    ids: EventIds, fields: dict
) -> None:
    with pytest.raises(ValidationError, match="start"):
        TaskSubmitted(ids=ids, **OLD_PAYLOAD, **fields)


@pytest.mark.parametrize("sweep_id", ["", "   ", 1])
def test_the_sweep_id_is_a_non_blank_string(sweep_id: object) -> None:
    with pytest.raises(ValidationError, match="sweep_id"):
        TaskSubmitted(ids=SWEEP_IDS, **OLD_PAYLOAD, sweep_id=sweep_id, repetition=1)


# --- domain is pure data ---


def test_domain_loads_nothing_from_storage_llm_or_orchestrator() -> None:
    code = (
        "import sys, devteam.domain.events, devteam.domain.models\n"
        "print(' '.join(sorted(m for m in sys.modules if m.startswith('devteam'))))"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [
        "devteam",
        "devteam.domain",
        "devteam.domain.events",
        "devteam.domain.models",
    ]

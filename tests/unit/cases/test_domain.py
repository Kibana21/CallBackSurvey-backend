"""Covers AC-F003-005, AC-F003-009, AC-F003-011, AC-F003-012 / TC-F003-005, -009, -011, -012
(unit decision tables over state-machines.md §1)."""

from __future__ import annotations

import pytest

from callbacksurvey.modules.cases.domain import (
    AVAILABLE,
    TRANSITIONS,
    can_start,
    decide_cancel,
)
from callbacksurvey.modules.cases.models import CASE_STATUSES

EXPECTED = {
    # (status, live attempt) -> (transition, http status, problem)
    ("PENDING_ASSIGNMENT", False): ("C5", 200, None),
    ("READY", False): ("C5", 200, None),
    ("IN_PROGRESS", True): ("C11", 202, None),
    ("CANCELLED", False): (None, 409, "ALREADY_CANCELLED"),
    ("CANCELLED", True): (None, 409, "ALREADY_CANCELLED"),
}


@pytest.mark.parametrize("status", CASE_STATUSES)
@pytest.mark.parametrize("live", [False, True])
def test_cancel_decision_table(status: str, live: bool) -> None:
    d = decide_cancel(
        status, has_live_attempt=live, cancel_requested=False, row_version=3, expected_row_version=3
    )
    expected = EXPECTED.get((status, live), (None, 409, "INVALID_STATE_TRANSITION"))
    assert (d.transition, d.http_status, d.problem) == expected


def test_terminal_and_flag_checks_precede_version_check() -> None:
    """AC-F003-012: a retry with a stale version learns the true outcome."""
    cancelled = decide_cancel(
        "CANCELLED",
        has_live_attempt=False,
        cancel_requested=False,
        row_version=4,
        expected_row_version=3,
    )
    assert cancelled.problem == "ALREADY_CANCELLED"
    flagged = decide_cancel(
        "IN_PROGRESS",
        has_live_attempt=True,
        cancel_requested=True,
        row_version=4,
        expected_row_version=3,
    )
    assert flagged.problem == "CANCEL_ALREADY_REQUESTED"
    stale = decide_cancel(
        "READY",
        has_live_attempt=False,
        cancel_requested=False,
        row_version=4,
        expected_row_version=3,
    )
    assert stale.problem == "VERSION_CONFLICT"


def test_transition_table_is_complete_and_cp02_subset() -> None:
    assert [t.id for t in TRANSITIONS] == [f"C{i}" for i in range(1, 24)]
    assert (
        {t.id for t in TRANSITIONS if t.checkpoint == "CP-02"}
        == AVAILABLE
        == {"C1", "C2", "C5", "C11"}
    )
    for t in TRANSITIONS:
        assert t.sources <= set(CASE_STATUSES)
        assert t.target == "=" or t.target in CASE_STATUSES


def test_no_attempt_driven_completion() -> None:
    """AC-F003-005: no attempt-ended transition ever leads to CLOSED."""
    attempt_driven = [t for t in TRANSITIONS if t.command.startswith("attempt_ended")]
    assert attempt_driven
    assert all(t.target != "CLOSED" for t in attempt_driven)


@pytest.mark.parametrize("status", CASE_STATUSES)
def test_start_guard(status: str) -> None:
    """AC-F003-011: unresolved assignment or a placeholder survey blocks any start."""
    assert can_start(status, has_assignment=False, survey_executable=True).reason == (
        "ASSIGNMENT_UNRESOLVED"
    )
    assert can_start(status, has_assignment=True, survey_executable=False).reason == (
        "SURVEY_NOT_EXECUTABLE"
    )
    allowed = can_start(status, has_assignment=True, survey_executable=True).allowed
    assert allowed is (status == "READY")

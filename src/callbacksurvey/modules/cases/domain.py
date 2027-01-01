"""Case lifecycle (state-machines.md §1). Pure, deterministic; no I/O.

All of C1-C23 are encoded so that the schema and enums stay stable, but only C1, C2, C5 and
C11 are reachable through CP-02 commands (F003 spec "Lifecycle and cancellation rules").
"""

from __future__ import annotations

from dataclasses import dataclass

TERMINAL = frozenset({"CLOSED", "CANCELLED"})


@dataclass(frozen=True)
class Transition:
    id: str
    sources: frozenset[str]  # empty = intake (no prior state)
    command: str
    target: str  # "=" keeps the status (flag-only transition)
    checkpoint: str


TRANSITIONS: tuple[Transition, ...] = (
    Transition("C1", frozenset(), "intake_assigned", "READY", "CP-02"),
    Transition("C2", frozenset(), "intake_unassigned", "PENDING_ASSIGNMENT", "CP-02"),
    Transition("C3", frozenset({"PENDING_ASSIGNMENT"}), "assign", "READY", "CP-03"),
    Transition("C4", frozenset({"READY"}), "reassign", "READY", "CP-03"),
    Transition("C5", frozenset({"PENDING_ASSIGNMENT", "READY"}), "cancel", "CANCELLED", "CP-02"),
    Transition("C6", frozenset({"READY"}), "schedule", "SCHEDULED", "CP-08"),
    Transition("C7", frozenset({"SCHEDULED"}), "withdraw_schedule", "READY", "CP-08"),
    Transition("C8", frozenset({"SCHEDULED"}), "cancel", "CANCELLED", "CP-08"),
    Transition("C9", frozenset({"READY"}), "start_attempt", "IN_PROGRESS", "CP-05"),
    Transition("C10", frozenset({"SCHEDULED"}), "claim_due_job", "IN_PROGRESS", "CP-08"),
    Transition("C11", frozenset({"IN_PROGRESS"}), "cancel", "=", "CP-02"),
    Transition(
        "C12", frozenset({"IN_PROGRESS"}), "attempt_ended_evaluable", "PENDING_EVALUATION", "CP-05"
    ),
    Transition("C13", frozenset({"IN_PROGRESS"}), "attempt_ended_retry", "READY", "CP-05"),
    Transition(
        "C14", frozenset({"IN_PROGRESS"}), "attempt_ended_cancel_requested", "CANCELLED", "CP-05"
    ),
    Transition(
        "C15", frozenset({"IN_PROGRESS"}), "attempt_ended_attention", "PENDING_REVIEW", "CP-05"
    ),
    Transition(
        "C16", frozenset({"PENDING_EVALUATION"}), "evaluation_succeeded", "PENDING_REVIEW", "CP-06"
    ),
    Transition(
        "C17",
        frozenset({"PENDING_EVALUATION"}),
        "evaluation_failed_retry",
        "PENDING_EVALUATION",
        "CP-06",
    ),
    Transition(
        "C18",
        frozenset({"PENDING_EVALUATION"}),
        "evaluation_failed_final",
        "PENDING_REVIEW",
        "CP-06",
    ),
    Transition("C19", frozenset({"PENDING_REVIEW"}), "review_claimed", "IN_REVIEW", "CP-06"),
    Transition("C20", frozenset({"IN_REVIEW"}), "review_released", "PENDING_REVIEW", "CP-06"),
    Transition(
        "C21", frozenset({"PENDING_REVIEW", "IN_REVIEW"}), "recall_approved", "READY", "CP-06"
    ),
    Transition("C22", frozenset({"IN_REVIEW"}), "close", "CLOSED", "CP-06"),
    Transition(
        "C23", frozenset({"PENDING_REVIEW", "IN_REVIEW"}), "cancel_terminal", "CANCELLED", "CP-06"
    ),
)
AVAILABLE = frozenset({"C1", "C2", "C5", "C11"})


@dataclass(frozen=True)
class CancelDecision:
    """Outcome of the CP-02 cancel command. `problem` is a problem code when rejected."""

    transition: str | None
    target: str | None
    http_status: int
    problem: str | None


def decide_cancel(
    status: str,
    *,
    has_live_attempt: bool,
    cancel_requested: bool,
    row_version: int,
    expected_row_version: int,
) -> CancelDecision:
    """Check order is normative (F003 spec): terminal/flag checks precede the version check."""
    if status == "CANCELLED":
        return CancelDecision(None, None, 409, "ALREADY_CANCELLED")
    if cancel_requested:
        return CancelDecision(None, None, 409, "CANCEL_ALREADY_REQUESTED")
    if status in {"PENDING_ASSIGNMENT", "READY"} and not has_live_attempt:
        chosen = "C5"
    elif status == "IN_PROGRESS" and has_live_attempt:
        chosen = "C11"
    else:
        return CancelDecision(None, None, 409, "INVALID_STATE_TRANSITION")
    if row_version != expected_row_version:
        return CancelDecision(None, None, 409, "VERSION_CONFLICT")
    t = next(x for x in TRANSITIONS if x.id == chosen)
    return CancelDecision(chosen, t.target, 200 if chosen == "C5" else 202, None)


@dataclass(frozen=True)
class StartGuard:
    allowed: bool
    reason: str | None


def can_start(status: str, *, has_assignment: bool, survey_executable: bool) -> StartGuard:
    """AC-F003-011: unresolved assignment or a non-executable survey blocks any start."""
    if not has_assignment:
        return StartGuard(False, "ASSIGNMENT_UNRESOLVED")
    if not survey_executable:
        return StartGuard(False, "SURVEY_NOT_EXECUTABLE")
    if status != "READY":
        return StartGuard(False, "STATE_NOT_STARTABLE")
    return StartGuard(True, None)

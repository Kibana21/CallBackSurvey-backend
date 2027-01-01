"""Case service (F003; FR-CASE-001..005). Owns callback_cases, snapshots, assignments,
case_events and call_attempts reads; writes outbox records through the outbox service.

Every state change writes its case event, outbox record and (via the caller) audit row in the
same transaction (ADR-011, ADR-014).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, exists, false, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from callbacksurvey.core.crypto import Keyring, SealedDocument
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.access.scope import Scope
from callbacksurvey.modules.cases.domain import TERMINAL, decide_cancel
from callbacksurvey.modules.cases.models import (
    LIVE_ATTEMPT_STATUSES,
    CallAttempt,
    CallbackCase,
    CaseAssignment,
    CaseContextSnapshot,
    CaseEvent,
)
from callbacksurvey.modules.configuration.schema import (
    MASKED,
    context_fields,
    masked_projection,
    summary_fields,
)
from callbacksurvey.modules.configuration.service import (
    PendingAssignment,
    ProgramVersionRecord,
    ResolvedAssignment,
)
from callbacksurvey.modules.outbox.service import enqueue

AGGREGATE = "callback_case"
EVENT_SCHEMA_VERSION = 1
PHONE_FIELD = {"pointer": "/phone_number", "label": "Phone number", "classification": "PII"}


@dataclass(frozen=True)
class Actor:
    actor_type: str  # STAFF | SOURCE | SYSTEM
    actor_ref: str


@dataclass(frozen=True)
class Filters:
    status: str | None = None
    program_code: str | None = None
    market_code: str | None = None
    source_code: str | None = None
    external_reference_id: str | None = None

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.__dict__, sort_keys=True).encode()).hexdigest()[:16]


# --- events --------------------------------------------------------------------------------


async def _record_event(
    session: AsyncSession,
    case: CallbackCase,
    event_type: str,
    payload: dict[str, Any],
    actor: Actor,
    correlation_id: str,
    now: datetime,
    schema_version: int = EVENT_SCHEMA_VERSION,
) -> None:
    case.last_event_sequence += 1
    event_id = uuid.uuid4()
    session.add(
        CaseEvent(
            event_id=event_id,
            organisation_id=case.organisation_id,
            case_id=case.id,
            sequence=case.last_event_sequence,
            event_type=event_type,
            schema_version=schema_version,
            occurred_at=now,
            actor_type=actor.actor_type,
            actor_ref=actor.actor_ref,
            correlation_id=correlation_id,
            payload=payload,
        )
    )
    await enqueue(
        session,
        {
            "event_id": str(event_id),
            "event_type": event_type,
            "schema_version": schema_version,
            "occurred_at": now.isoformat().replace("+00:00", "Z"),
            "correlation_id": correlation_id,
            "aggregate_type": AGGREGATE,
            "aggregate_id": str(case.id),
            "aggregate_version": case.row_version,
            "case_id": str(case.id),
            "attempt_id": None,
            "session_id": None,
            "sequence": case.last_event_sequence,
            "payload": payload,
        },
        now,
    )


# --- creation (intake) ---------------------------------------------------------------------


async def create_from_intake(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    request_id: uuid.UUID,
    source_id: uuid.UUID,
    source_code: str,
    is_synthetic: bool,
    external_reference_id: str,
    pv: ProgramVersionRecord,
    variables: dict[str, Any],
    phone_number: str | None,
    assignment: ResolvedAssignment | PendingAssignment,
    keyring: Keyring,
    actor: Actor,
    correlation_id: str,
    now: datetime,
    checkpoint: Callable[[str], None],
) -> CallbackCase:
    resolved = isinstance(assignment, ResolvedAssignment)
    case = CallbackCase(
        id=uuid.uuid4(),
        organisation_id=organisation_id,
        request_id=request_id,
        source_id=source_id,
        source_code=source_code,
        external_reference_id=external_reference_id,
        program_code=pv.program_code,
        market_code=pv.market_code,
        program_version_id=pv.id,
        status="READY" if resolved else "PENDING_ASSIGNMENT",
        is_synthetic=is_synthetic,
        assignment_reason=None if isinstance(assignment, ResolvedAssignment) else assignment.reason,
        row_version=0,
        last_event_sequence=0,
        created_at=now,
        updated_at=now,
    )
    session.add(case)
    await session.flush()
    checkpoint("after_case")
    document: dict[str, Any] = {"variables": variables}
    if phone_number is not None:
        document["phone_number"] = phone_number
    sealed = keyring.seal(
        document,
        case_id=str(case.id),
        program_version_id=str(pv.id),
        schema_hash=pv.input_schema_hash,
    )
    projection: dict[str, Any] = {"variables": masked_projection(pv.input_schema, variables)}
    if phone_number is not None:
        projection["phone_number"] = dict(MASKED)
    session.add(
        CaseContextSnapshot(
            id=uuid.uuid4(),
            case_id=case.id,
            program_version_id=pv.id,
            input_schema_hash=pv.input_schema_hash,
            kek_id=sealed.kek_id,
            wrapped_dek=sealed.wrapped_dek,
            nonce=sealed.nonce,
            ciphertext=sealed.ciphertext,
            aad_version=sealed.aad_version,
            masked_projection=projection,
            received_at=now,
        )
    )
    await session.flush()
    checkpoint("after_snapshot")
    assignment_id: uuid.UUID | None = None
    if isinstance(assignment, ResolvedAssignment):
        assignment_id = uuid.uuid4()
        session.add(
            CaseAssignment(
                id=assignment_id,
                case_id=case.id,
                program_version_id=assignment.program_version_id,
                survey_version_id=assignment.survey_version_id,
                assignment_rule_version_id=assignment.assignment_rule_version_id,
                survey_code=assignment.survey_code,
                configuration_hash=assignment.configuration_hash,
                basis=assignment.basis,
                actor_type="SYSTEM",
                actor_ref="system:intake",
                effective_at=now,
            )
        )
        await session.flush()
    checkpoint("after_assignment")
    await _record_event(
        session,
        case,
        "CALLBACK_REQUEST_ACCEPTED",
        {
            "request_id": str(request_id),
            "source_id": str(source_id),
            "program_code": pv.program_code,
            "market_code": pv.market_code,
            "program_version_id": str(pv.id),
            "input_schema_hash": pv.input_schema_hash,
            "is_synthetic": is_synthetic,
            "initial_status": case.status,
        },
        actor,
        correlation_id,
        now,
    )
    if isinstance(assignment, ResolvedAssignment):
        await _record_event(
            session,
            case,
            "CASE_ASSIGNED",
            {
                "assignment_id": str(assignment_id),
                "program_version_id": str(assignment.program_version_id),
                "survey_version_id": str(assignment.survey_version_id),
                "assignment_rule_version_id": str(assignment.assignment_rule_version_id),
                "configuration_hash": assignment.configuration_hash,
                "basis": assignment.basis,
            },
            Actor("SYSTEM", "system:intake"),
            correlation_id,
            now,
        )
    else:
        await _record_event(
            session,
            case,
            "CASE_ASSIGNMENT_REQUIRED",
            {"assignment_reason": assignment.reason},
            Actor("SYSTEM", "system:intake"),
            correlation_id,
            now,
        )
    await session.flush()
    checkpoint("after_events")
    return case


async def case_for_request(session: AsyncSession, request_id: uuid.UUID) -> CallbackCase | None:
    return (
        await session.execute(select(CallbackCase).where(CallbackCase.request_id == request_id))
    ).scalar_one_or_none()


# --- reads ---------------------------------------------------------------------------------


def scope_predicate(scopes: list[Scope] | None) -> ColumnElement[bool]:
    """SQL predicate from the caller's S-level assignment scopes (None = organisation-wide)."""
    if scopes is None:
        return true()
    if not scopes:
        return false()
    parts: list[ColumnElement[bool]] = []
    for sc in scopes:
        conds: list[ColumnElement[bool]] = []
        if sc.market_codes is not None:
            conds.append(CallbackCase.market_code.in_(sc.market_codes))
        if sc.program_codes is not None:
            conds.append(CallbackCase.program_code.in_(sc.program_codes))
        if sc.source_codes is not None:
            conds.append(CallbackCase.source_code.in_(sc.source_codes))
        parts.append(and_(*conds) if conds else true())
    return or_(*parts)


async def list_cases(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    *,
    scopes: list[Scope] | None,
    filters: Filters,
    after: tuple[datetime, uuid.UUID] | None,
    limit: int,
) -> tuple[list[CallbackCase], bool]:
    q = select(CallbackCase).where(
        CallbackCase.organisation_id == organisation_id, scope_predicate(scopes)
    )
    for col, value in (
        (CallbackCase.status, filters.status),
        (CallbackCase.program_code, filters.program_code),
        (CallbackCase.market_code, filters.market_code),
        (CallbackCase.source_code, filters.source_code),
        (CallbackCase.external_reference_id, filters.external_reference_id),
    ):
        if value is not None:
            q = q.where(col == value)
    if after is not None:
        q = q.where(
            or_(
                CallbackCase.created_at < after[0],
                and_(CallbackCase.created_at == after[0], CallbackCase.id < after[1]),
            )
        )
    rows = list(
        (
            await session.execute(
                q.order_by(CallbackCase.created_at.desc(), CallbackCase.id.desc()).limit(limit + 1)
            )
        ).scalars()
    )
    return rows[:limit], len(rows) > limit


async def get_case(
    session: AsyncSession, organisation_id: uuid.UUID, case_id: uuid.UUID
) -> CallbackCase | None:
    return (
        await session.execute(
            select(CallbackCase).where(
                CallbackCase.organisation_id == organisation_id, CallbackCase.id == case_id
            )
        )
    ).scalar_one_or_none()


async def has_live_attempt(session: AsyncSession, case_id: uuid.UUID) -> bool:
    return bool(
        await session.scalar(
            select(
                exists().where(
                    CallAttempt.case_id == case_id, CallAttempt.status.in_(LIVE_ATTEMPT_STATUSES)
                )
            )
        )
    )


async def has_unresolved_cases(session: AsyncSession, program_version_id: uuid.UUID) -> bool:
    """True while any case that is not closed or cancelled is pinned to the program version.

    Used by configuration retirement (CP-03): such a case still needs its pinned program
    version and that version's survey selection, for example to be assigned or re-checked."""
    row = await session.execute(
        select(CallbackCase.id)
        .where(
            CallbackCase.program_version_id == program_version_id,
            CallbackCase.status.not_in(tuple(TERMINAL)),
        )
        .limit(1)
    )
    return row.first() is not None


async def current_assignment(session: AsyncSession, case_id: uuid.UUID) -> CaseAssignment | None:
    """The assignment in force: the one no later assignment replaces. Replaced rows are kept
    unaltered, so the current row is found by the absence of a successor."""
    later = aliased(CaseAssignment)
    return (
        await session.execute(
            select(CaseAssignment).where(
                CaseAssignment.case_id == case_id,
                ~exists().where(later.supersedes_id == CaseAssignment.id),
            )
        )
    ).scalar_one_or_none()


async def assignment_history(session: AsyncSession, case_id: uuid.UUID) -> list[CaseAssignment]:
    rows = await session.execute(
        select(CaseAssignment)
        .where(CaseAssignment.case_id == case_id)
        .order_by(CaseAssignment.effective_at, CaseAssignment.id)
    )
    return list(rows.scalars())


async def has_any_attempt(session: AsyncSession, case_id: uuid.UUID) -> bool:
    """True once any call attempt has ever been created for the case (RS-3, RS-4)."""
    return bool(await session.scalar(select(exists().where(CallAttempt.case_id == case_id))))


async def lock_case(
    session: AsyncSession, organisation_id: uuid.UUID, case_id: uuid.UUID
) -> CallbackCase | None:
    return (
        await session.execute(
            select(CallbackCase)
            .where(CallbackCase.organisation_id == organisation_id, CallbackCase.id == case_id)
            .with_for_update()
        )
    ).scalar_one_or_none()


# --- assignment commands (CP-03; state-machines C3, C4) --------------------------------------

ASSIGNMENT_EVENT_SCHEMA_VERSION = 2


async def apply_assignment(
    session: AsyncSession,
    case: CallbackCase,
    resolved: ResolvedAssignment,
    *,
    decision_id: uuid.UUID,
    trigger: str,
    reason_code: str,
    actor: Actor,
    correlation_id: str,
    now: datetime,
) -> tuple[CaseAssignment, CaseAssignment | None]:
    """Pin a survey version to a locked case: C3 for a waiting case, C4 for a READY case. The
    previous assignment row is never altered; the new row records which one it replaces."""
    previous = await current_assignment(session, case.id)
    row = CaseAssignment(
        id=uuid.uuid4(),
        case_id=case.id,
        program_version_id=resolved.program_version_id,
        survey_version_id=resolved.survey_version_id,
        assignment_rule_version_id=resolved.assignment_rule_version_id,
        survey_code=resolved.survey_code,
        configuration_hash=resolved.configuration_hash,
        basis=resolved.basis,
        actor_type=actor.actor_type,
        actor_ref=actor.actor_ref,
        effective_at=now,
        supersedes_id=previous.id if previous else None,
        reason_code=reason_code,
    )
    session.add(row)
    case.status = "READY"
    case.assignment_reason = None
    case.row_version += 1
    case.updated_at = now
    await session.flush()
    payload: dict[str, Any] = {
        "assignment_id": str(row.id),
        "program_version_id": str(row.program_version_id),
        "survey_version_id": str(row.survey_version_id),
        "assignment_rule_version_id": str(row.assignment_rule_version_id),
        "configuration_hash": row.configuration_hash,
        "basis": row.basis,
        "trigger": trigger,
        "reason_code": reason_code,
        "decision_id": str(decision_id),
    }
    if previous is not None:
        payload["supersedes_assignment_id"] = str(previous.id)
    await _record_event(
        session,
        case,
        "CASE_ASSIGNED",
        payload,
        actor,
        correlation_id,
        now,
        ASSIGNMENT_EVENT_SCHEMA_VERSION,
    )
    await session.flush()
    return row, previous


async def keep_pending(
    session: AsyncSession,
    case: CallbackCase,
    reason: str,
    *,
    decision_id: uuid.UUID,
    trigger: str,
    actor: Actor,
    correlation_id: str,
    now: datetime,
) -> None:
    """A re-evaluation selected no survey. A waiting case keeps waiting with the current
    reason (an event is written when the reason changed); a READY case keeps its assignment."""
    if case.status != "PENDING_ASSIGNMENT" or case.assignment_reason == reason:
        return
    case.assignment_reason = reason
    case.row_version += 1
    case.updated_at = now
    await _record_event(
        session,
        case,
        "CASE_ASSIGNMENT_REQUIRED",
        {"assignment_reason": reason, "trigger": trigger, "decision_id": str(decision_id)},
        actor,
        correlation_id,
        now,
        ASSIGNMENT_EVENT_SCHEMA_VERSION,
    )
    await session.flush()


async def pending_cases(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    program_code: str,
    market_code: str,
    *,
    scopes: list[Scope] | None,
    limit: int,
) -> tuple[list[uuid.UUID], bool]:
    """Oldest waiting cases of a program inside the caller's scope (RS-5)."""
    rows = list(
        (
            await session.execute(
                select(CallbackCase.id)
                .where(
                    CallbackCase.organisation_id == organisation_id,
                    CallbackCase.program_code == program_code,
                    CallbackCase.market_code == market_code,
                    CallbackCase.status == "PENDING_ASSIGNMENT",
                    scope_predicate(scopes),
                )
                .order_by(CallbackCase.created_at, CallbackCase.id)
                .limit(limit + 1)
            )
        ).scalars()
    )
    return rows[:limit], len(rows) > limit


async def affected_cases(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    survey_version_id: uuid.UUID,
    *,
    scopes: list[Scope] | None,
    has_attempt: bool | None,
    after: tuple[datetime, uuid.UUID] | None,
    limit: int,
) -> tuple[list[tuple[CallbackCase, CaseAssignment, bool]], bool]:
    """Open cases whose current assignment pins the survey version (§12 rule 2)."""
    later = aliased(CaseAssignment)
    attempted = exists().where(CallAttempt.case_id == CallbackCase.id)
    q = (
        select(CallbackCase, CaseAssignment, attempted)
        .join(CaseAssignment, CaseAssignment.case_id == CallbackCase.id)
        .where(
            CallbackCase.organisation_id == organisation_id,
            CaseAssignment.survey_version_id == survey_version_id,
            ~exists().where(later.supersedes_id == CaseAssignment.id),
            CallbackCase.status.not_in(tuple(TERMINAL)),
            scope_predicate(scopes),
        )
    )
    if has_attempt is not None:
        q = q.where(attempted if has_attempt else ~attempted)
    if after is not None:
        q = q.where(
            or_(
                CallbackCase.created_at < after[0],
                and_(CallbackCase.created_at == after[0], CallbackCase.id < after[1]),
            )
        )
    rows = [
        (r[0], r[1], bool(r[2]))
        for r in await session.execute(
            q.order_by(CallbackCase.created_at.desc(), CallbackCase.id.desc()).limit(limit + 1)
        )
    ]
    return rows[:limit], len(rows) > limit


async def affected_count(session: AsyncSession, survey_version_id: uuid.UUID) -> int:
    later = aliased(CaseAssignment)
    return int(
        await session.scalar(
            select(func.count())
            .select_from(CallbackCase)
            .join(CaseAssignment, CaseAssignment.case_id == CallbackCase.id)
            .where(
                CaseAssignment.survey_version_id == survey_version_id,
                ~exists().where(later.supersedes_id == CaseAssignment.id),
                CallbackCase.status.not_in(tuple(TERMINAL)),
            )
        )
        or 0
    )


async def snapshot(session: AsyncSession, case_id: uuid.UUID) -> CaseContextSnapshot:
    return (
        await session.execute(
            select(CaseContextSnapshot).where(CaseContextSnapshot.case_id == case_id)
        )
    ).scalar_one()


async def timeline(
    session: AsyncSession, case_id: uuid.UUID, *, after_sequence: int, limit: int
) -> tuple[list[CaseEvent], bool]:
    rows = list(
        (
            await session.execute(
                select(CaseEvent)
                .where(CaseEvent.case_id == case_id, CaseEvent.sequence > after_sequence)
                .order_by(CaseEvent.sequence)
                .limit(limit + 1)
            )
        ).scalars()
    )
    return rows[:limit], len(rows) > limit


def summary_context(pv: ProgramVersionRecord, snap: CaseContextSnapshot) -> list[dict[str, Any]]:
    """Masked, labelled fields from the stored projection (no decryption)."""
    proj = snap.masked_projection
    fields: list[dict[str, Any]] = []
    if "phone_number" in proj:
        fields.append({**PHONE_FIELD, "masked": True})
    fields += summary_fields(pv.input_schema, proj.get("variables", {}))
    return fields


def decrypt_context(keyring: Keyring, snap: CaseContextSnapshot) -> dict[str, Any]:
    plaintext = keyring.open(
        SealedDocument(
            snap.kek_id, snap.wrapped_dek, snap.nonce, snap.ciphertext, snap.aad_version
        ),
        case_id=str(snap.case_id),
        program_version_id=str(snap.program_version_id),
        schema_hash=snap.input_schema_hash,
    )
    document = json.loads(plaintext)
    if not isinstance(document, dict):
        raise ValueError("context document is not an object")
    return document


def full_context_fields(pv: ProgramVersionRecord, document: dict[str, Any]) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    if "phone_number" in document:
        fields.append({**PHONE_FIELD, "value": document["phone_number"]})
    fields += context_fields(pv.input_schema, document.get("variables", {}))
    return fields


# --- cancel ----------------------------------------------------------------------------------


async def cancel(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    case_id: uuid.UUID,
    reason_code: str,
    expected_row_version: int,
    actor: Actor,
    correlation_id: str,
    now: datetime,
    in_scope: Callable[[CallbackCase], bool],
) -> tuple[CallbackCase, str]:
    """Returns (case, transition). Rejections raise ProblemError with no side effects."""
    case = (
        await session.execute(
            select(CallbackCase)
            .where(CallbackCase.organisation_id == organisation_id, CallbackCase.id == case_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if case is None or not in_scope(case):
        raise ProblemError(404, "NOT_FOUND")
    live = await has_live_attempt(session, case.id)
    decision = decide_cancel(
        case.status,
        has_live_attempt=live,
        cancel_requested=case.cancel_requested_at is not None,
        row_version=case.row_version,
        expected_row_version=expected_row_version,
    )
    if decision.problem is not None:
        raise ProblemError(decision.http_status, decision.problem)
    assert decision.transition is not None  # noqa: S101 - set whenever problem is None
    case.row_version += 1
    case.updated_at = now
    if decision.transition == "C5":
        previous = case.status
        case.status = "CANCELLED"
        case.cancel_reason_code = reason_code
        case.cancelled_at, case.cancelled_by = now, actor.actor_ref
        await _record_event(
            session,
            case,
            "CASE_STATUS_CHANGED",
            {
                "from_status": previous,
                "to_status": "CANCELLED",
                "transition": "C5",
                "reason_code": reason_code,
            },
            actor,
            correlation_id,
            now,
        )
    else:
        case.cancel_requested_at, case.cancel_requested_by = now, actor.actor_ref
        case.cancel_reason_code = reason_code
        await _record_event(
            session,
            case,
            "CASE_CANCEL_REQUESTED",
            {"requested_at": now.isoformat().replace("+00:00", "Z"), "reason_code": reason_code},
            actor,
            correlation_id,
            now,
        )
    await session.flush()
    return case, decision.transition

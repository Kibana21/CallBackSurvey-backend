"""Audit search and integrity verification (AC-F001-016/017/019)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from sqlalchemy import select

from callbacksurvey.api.deps import AuthzContext, DbDep, require
from callbacksurvey.api.schemas import (
    AuditEventDto,
    AuditEventPage,
    AuditVerificationRequest,
    AuditVerificationResultDto,
)
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.core.logging import get_logger
from callbacksurvey.core.pagination import MAX_LIMIT, decode_cursor, encode_cursor
from callbacksurvey.modules.audit.models import AuditEvent
from callbacksurvey.modules.audit.service import VerificationRangeError, verify_chain
from callbacksurvey.modules.audit.writer import AuditEntry

router = APIRouter()
log = get_logger("callbacksurvey.audit")
ActionPattern = Annotated[str | None, Query(pattern=r"^[a-z][a-z0-9_.]{1,127}$")]
CorrelationQ = Annotated[str | None, Query(pattern=r"^[A-Za-z0-9._-]{1,128}$")]


@router.get("/api/v1/audit-events", response_model=AuditEventPage)
async def list_audit_events(
    request: Request,
    db: DbDep,
    ctx: AuthzContext = require("audit.read"),
    cursor: Annotated[str | None, Query(max_length=512)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 25,
    occurred_from: datetime | None = None,
    occurred_to: datetime | None = None,
    action: ActionPattern = None,
    entity_type: Annotated[str | None, Query(max_length=64)] = None,
    entity_ref: Annotated[str | None, Query(max_length=128)] = None,
    actor_ref: Annotated[str | None, Query(max_length=128)] = None,
    correlation_id: CorrelationQ = None,
    outcome: Literal["SUCCEEDED", "DENIED", "FAILED"] | None = None,
) -> AuditEventPage:
    cur = decode_cursor(cursor, ("s",))
    filters: dict[str, Any] = {
        k: v
        for k, v in {
            "occurred_from": occurred_from.isoformat() if occurred_from else None,
            "occurred_to": occurred_to.isoformat() if occurred_to else None,
            "action": action,
            "entity_type": entity_type,
            "outcome": outcome,
            "has_entity_ref": bool(entity_ref) or None,
            "has_actor_ref": bool(actor_ref) or None,
            "has_correlation_id": bool(correlation_id) or None,
        }.items()
        if v is not None
    }
    # Audited read: committed BEFORE results are returned; fail closed (audit-integrity §4).
    try:
        async with db.unit_of_work() as s:
            await ctx.org.writer.append(
                s,
                AuditEntry(
                    action="audit.queried",
                    outcome="SUCCEEDED",
                    actor_type="STAFF",
                    actor_ref=ctx.principal.actor_ref,
                    details={"filters": filters, "limit": limit, "has_cursor": cur is not None},
                ),
            )
    except Exception:
        log.error("audit_query_audit_write_failed")
        raise ProblemError(503, "DEPENDENCY_UNAVAILABLE") from None
    q = select(AuditEvent).where(AuditEvent.chain_id == ctx.org.writer.chain_id)
    if occurred_from is not None:
        q = q.where(AuditEvent.occurred_at >= occurred_from)
    if occurred_to is not None:
        q = q.where(AuditEvent.occurred_at <= occurred_to)
    for col_name, val in [
        ("action", action),
        ("entity_type", entity_type),
        ("entity_ref", entity_ref),
        ("actor_ref", actor_ref),
        ("correlation_id", correlation_id),
        ("outcome", outcome),
    ]:
        if val is not None:
            q = q.where(getattr(AuditEvent, col_name) == val)
    if cur is not None:
        q = q.where(AuditEvent.sequence < int(cur["s"]))
    q = q.order_by(AuditEvent.sequence.desc()).limit(limit + 1)
    async with db.session() as s:
        rows = list((await s.execute(q)).scalars())
    page, more = rows[:limit], len(rows) > limit
    items = [AuditEventDto.model_validate(r, from_attributes=True) for r in page]
    nxt = encode_cursor({"s": page[-1].sequence}) if more and page else None
    return AuditEventPage(items=items, next_cursor=nxt)


@router.post("/api/v1/audit-integrity/verifications", response_model=AuditVerificationResultDto)
async def verify_audit_integrity(
    request: Request,
    body: AuditVerificationRequest,
    db: DbDep,
    ctx: AuthzContext = require("audit.verify"),
) -> AuditVerificationResultDto:
    chain = body.chain_id or ctx.org.writer.chain_id
    if chain != ctx.org.writer.chain_id:
        raise ProblemError(
            422, "VALIDATION_FAILED", errors=[{"pointer": "/chain_id", "code": "unknown_chain"}]
        )
    if body.from_sequence and body.to_sequence and body.from_sequence > body.to_sequence:
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/from_sequence", "code": "range_inverted"}],
        )
    try:
        async with db.session() as s:
            r = await verify_chain(
                s, chain, body.from_sequence, body.to_sequence, request.app.state.clock.now()
            )
    except VerificationRangeError:
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/to_sequence", "code": "range_too_large"}],
        ) from None
    async with db.unit_of_work() as s:
        await ctx.org.writer.append(
            s,
            AuditEntry(
                action="audit.verified",
                outcome="SUCCEEDED",
                actor_type="STAFF",
                actor_ref=ctx.principal.actor_ref,
                details={
                    "verification_id": str(r.verification_id),
                    "chain_id": chain,
                    "status": r.status,
                    "from_sequence": r.from_sequence,
                    "to_sequence": r.to_sequence,
                    "checked_count": r.checked_count,
                    "first_broken_sequence": r.first_broken_sequence,
                    "failure_reason": r.failure_reason,
                },
            ),
        )
    return AuditVerificationResultDto(**r.__dict__)

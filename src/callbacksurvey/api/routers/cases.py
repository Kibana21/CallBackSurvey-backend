"""Callback case management (F003): worklist, detail, timeline, context, cancel."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from callbacksurvey.api.deps import (
    AuthzContext,
    CaseReader,
    DbDep,
    OrgDep,
    enforce_resource_scope,
    require,
    require_case_reader,
)
from callbacksurvey.api.schemas_cp02 import (
    CancelCommand,
    CancellationDto,
    CaseAssignmentDto,
    CaseContextDto,
    CaseDetailDto,
    CasePage,
    CaseStatus,
    CaseSummaryDto,
    CaseTimelineEventDto,
    CaseTimelinePage,
    Code,
    ContextSummaryDto,
    ExternalReference,
    Market,
    SourceCaseViewDto,
)
from callbacksurvey.core.correlation import current_correlation_id
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.core.pagination import MAX_LIMIT, decode_cursor, encode_cursor
from callbacksurvey.modules.access.policy import decide, granting_scopes
from callbacksurvey.modules.access.scope import ResourceScope
from callbacksurvey.modules.audit.writer import AuditEntry
from callbacksurvey.modules.cases import service as cases
from callbacksurvey.modules.cases.models import CallbackCase, CaseEvent
from callbacksurvey.modules.configuration import service as configuration

router = APIRouter()
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
NO_STORE = {"Cache-Control": "no-store"}


def _resource(org_code: str, c: CallbackCase) -> ResourceScope:
    return ResourceScope(
        org_code,
        market_code=c.market_code,
        program_code=c.program_code,
        source_code=c.source_code,
        required=("market_code", "program_code", "source_code"),
    )


def _summary(c: CallbackCase, assigned: bool) -> CaseSummaryDto:
    return CaseSummaryDto(
        case_id=c.id,
        external_reference_id=c.external_reference_id,
        source_code=c.source_code,
        program_code=c.program_code,
        market_code=c.market_code,
        status=c.status,
        is_synthetic=c.is_synthetic,
        assignment_state="ASSIGNED" if assigned else "UNRESOLVED",
        cancel_requested_at=c.cancel_requested_at,
        sla_due_at=c.sla_due_at,
        created_at=c.created_at,
        updated_at=c.updated_at,
    )


def _cancellation(c: CallbackCase) -> CancellationDto | None:
    if c.cancelled_at is not None and c.cancel_reason_code and c.cancelled_by:
        return CancellationDto(
            state="COMPLETED",
            reason_code=c.cancel_reason_code,
            requested_at=c.cancel_requested_at or c.cancelled_at,
            requested_by=c.cancel_requested_by or c.cancelled_by,
            completed_at=c.cancelled_at,
        )
    if c.cancel_requested_at is not None and c.cancel_reason_code and c.cancel_requested_by:
        return CancellationDto(
            state="REQUESTED",
            reason_code=c.cancel_reason_code,
            requested_at=c.cancel_requested_at,
            requested_by=c.cancel_requested_by,
            completed_at=None,
        )
    return None


async def _detail(db: DbDep, c: CallbackCase) -> CaseDetailDto:
    async with db.session() as s:
        pv = await configuration.get_program_version(s, c.program_version_id)
        snap = await cases.snapshot(s, c.id)
        a = await cases.current_assignment(s, c.id)
        live = await cases.has_live_attempt(s, c.id)
    assert pv is not None  # noqa: S101 - FK guarantees presence
    return CaseDetailDto(
        case_id=c.id,
        external_reference_id=c.external_reference_id,
        source_code=c.source_code,
        program_code=c.program_code,
        market_code=c.market_code,
        program_version_id=c.program_version_id,
        status=c.status,
        is_synthetic=c.is_synthetic,
        created_at=c.created_at,
        updated_at=c.updated_at,
        row_version=c.row_version,
        assignment=CaseAssignmentDto(
            assignment_id=a.id,
            program_version_id=a.program_version_id,
            survey_version_id=a.survey_version_id,
            survey_code=a.survey_code,
            assignment_rule_version_id=a.assignment_rule_version_id,
            configuration_hash=a.configuration_hash,
            basis=a.basis,
            effective_at=a.effective_at,
        )
        if a
        else None,
        assignment_reason=c.assignment_reason,
        has_live_attempt=live,
        cancel_requested_at=c.cancel_requested_at,
        cancellation=_cancellation(c),
        sla_due_at=c.sla_due_at,
        attention_reason=c.attention_reason,
        effective_outcome=c.effective_outcome,
        context_summary=ContextSummaryDto(
            program_version_id=pv.id,
            input_schema_hash=pv.input_schema_hash,
            fields=cases.summary_context(pv, snap),
        ),
    )


async def _case_in_scope(
    request: Request, db: DbDep, ctx: AuthzContext, case_id: uuid.UUID, permission: str
) -> CallbackCase:
    async with db.session() as s:
        c = await cases.get_case(s, ctx.org.organisation_id, case_id)
    if c is None:
        raise ProblemError(404, "NOT_FOUND")
    await enforce_resource_scope(
        request, db, ctx, permission, _resource(ctx.org.organisation_code, c)
    )
    return c


@router.get("/api/v1/callback-cases", response_model=CasePage)
async def list_cases(
    db: DbDep,
    ctx: AuthzContext = require("case.read"),
    cursor: Annotated[str | None, Query(max_length=512)] = None,
    limit: Limit = 25,
    status: CaseStatus | None = None,
    program_code: Code | None = None,
    market_code: Market | None = None,
    source_code: Code | None = None,
    external_reference_id: ExternalReference | None = None,
) -> CasePage:
    filters = cases.Filters(status, program_code, market_code, source_code, external_reference_id)
    cur = decode_cursor(cursor, ("t", "i", "f"))
    if cur is not None and cur["f"] != filters.digest():
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/query/cursor", "code": "invalid_cursor"}],
        )
    try:
        after = (datetime.fromisoformat(cur["t"]), uuid.UUID(cur["i"])) if cur else None
    except (TypeError, ValueError):
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/query/cursor", "code": "invalid_cursor"}],
        ) from None
    scopes = granting_scopes(ctx.assignments, ctx.grants, "case.read", ctx.org.organisation_code)
    async with db.session() as s:
        rows, more = await cases.list_cases(
            s, ctx.org.organisation_id, scopes=scopes, filters=filters, after=after, limit=limit
        )
        items = [_summary(c, await cases.current_assignment(s, c.id) is not None) for c in rows]
    nxt = (
        encode_cursor(
            {"t": rows[-1].created_at.isoformat(), "i": str(rows[-1].id), "f": filters.digest()}
        )
        if more and rows
        else None
    )
    return CasePage(items=items, next_cursor=nxt)


@router.get(
    "/api/v1/callback-cases/{case_id}",
    response_model=None,
    responses={200: {"model": CaseDetailDto}},
)
async def get_case(
    request: Request,
    case_id: uuid.UUID,
    db: DbDep,
    org: OrgDep,
    reader: CaseReader = require_case_reader(),
) -> JSONResponse:
    if reader.source is not None:
        source = reader.source.source
        async with db.session() as s:
            c = await cases.get_case(s, org.organisation_id, case_id)
        if c is None or c.source_id != source.id:
            raise ProblemError(404, "NOT_FOUND")
        view = SourceCaseViewDto(
            case_id=c.id,
            external_reference_id=c.external_reference_id,
            program_code=c.program_code,
            market_code=c.market_code,
            status=c.status,
            created_at=c.created_at,
            updated_at=c.updated_at,
        )
        return JSONResponse(view.model_dump(mode="json"))
    assert reader.staff is not None  # noqa: S101 - one of the two is always set
    c = await _case_in_scope(request, db, reader.staff, case_id, "case.read")
    return JSONResponse((await _detail(db, c)).model_dump(mode="json"))


def _timeline_item(e: CaseEvent) -> CaseTimelineEventDto:
    p: dict[str, Any] = e.payload
    from_status = p.get("from_status")
    to_status = p.get("to_status") or (
        p.get("initial_status") if e.event_type == "CALLBACK_REQUEST_ACCEPTED" else None
    )
    code = p.get("reason_code") or p.get("basis") or p.get("assignment_reason")
    return CaseTimelineEventDto(
        event_id=e.event_id,
        sequence=e.sequence,
        event_type=e.event_type,
        occurred_at=e.occurred_at,
        actor_type=e.actor_type,
        actor_ref=e.actor_ref,
        from_status=from_status,
        to_status=to_status,
        code=code,
    )


@router.get("/api/v1/callback-cases/{case_id}/timeline", response_model=CaseTimelinePage)
async def get_case_timeline(
    request: Request,
    case_id: uuid.UUID,
    db: DbDep,
    ctx: AuthzContext = require("case.read"),
    cursor: Annotated[str | None, Query(max_length=512)] = None,
    limit: Limit = 25,
) -> CaseTimelinePage:
    c = await _case_in_scope(request, db, ctx, case_id, "case.read")
    cur = decode_cursor(cursor, ("s",))
    after = cur["s"] if cur else 0
    if not isinstance(after, int) or after < 0:
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/query/cursor", "code": "invalid_cursor"}],
        )
    async with db.session() as s:
        events, more = await cases.timeline(s, c.id, after_sequence=after, limit=limit)
    nxt = encode_cursor({"s": events[-1].sequence}) if more and events else None
    return CaseTimelinePage(items=[_timeline_item(e) for e in events], next_cursor=nxt)


@router.get("/api/v1/callback-cases/{case_id}/context", response_model=None)
async def get_case_context(
    request: Request,
    case_id: uuid.UUID,
    db: DbDep,
    ctx: AuthzContext = require("case.read_context"),
) -> JSONResponse:
    """Decrypt only after authorisation; audit is committed before any value is returned."""
    c = await _case_in_scope(request, db, ctx, case_id, "case.read_context")
    async with db.session() as s:
        pv = await configuration.get_program_version(s, c.program_version_id)
        snap = await cases.snapshot(s, c.id)
    assert pv is not None  # noqa: S101 - FK guarantees presence
    labelled = cases.summary_context(pv, snap)
    pointers = [f["pointer"] for f in labelled]
    try:
        async with db.unit_of_work() as s:
            await ctx.org.writer.append(
                s,
                AuditEntry(
                    action="case.context_viewed",
                    outcome="SUCCEEDED",
                    actor_type="STAFF",
                    actor_ref=ctx.principal.actor_ref,
                    entity_type="callback_case",
                    entity_ref=str(c.id),
                    details={"case_id": str(c.id), "field_pointers": pointers[:100]},
                ),
            )
    except Exception:
        raise ProblemError(503, "DEPENDENCY_UNAVAILABLE", headers=NO_STORE) from None
    document = cases.decrypt_context(request.app.state.keyring, snap)
    dto = CaseContextDto(
        case_id=c.id,
        program_version_id=pv.id,
        input_schema_hash=pv.input_schema_hash,
        received_at=snap.received_at,
        phone_number=document.get("phone_number"),
        variables=document.get("variables", {}),
        fields=cases.full_context_fields(pv, document),
    )
    return JSONResponse(dto.model_dump(mode="json"), headers=NO_STORE)


@router.post("/api/v1/callback-cases/{case_id}/cancel", response_model=CaseDetailDto)
async def cancel_case(
    request: Request,
    case_id: uuid.UUID,
    body: CancelCommand,
    db: DbDep,
    ctx: AuthzContext = require("case.cancel"),
) -> JSONResponse:
    await _case_in_scope(request, db, ctx, case_id, "case.cancel")
    org_code = ctx.org.organisation_code

    def in_scope(c: CallbackCase) -> bool:
        return decide(
            ctx.assignments, ctx.grants, "case.cancel", org_code, _resource(org_code, c)
        ).allowed

    async with db.unit_of_work() as s:
        c, transition = await cases.cancel(
            s,
            organisation_id=ctx.org.organisation_id,
            case_id=case_id,
            reason_code=body.reason_code,
            expected_row_version=body.expected_row_version,
            actor=cases.Actor("STAFF", ctx.principal.actor_ref),
            correlation_id=current_correlation_id(),
            now=request.app.state.clock.now(),
            in_scope=in_scope,
        )
        await ctx.org.writer.append(
            s,
            AuditEntry(
                action="case.cancelled" if transition == "C5" else "case.cancel_requested",
                outcome="SUCCEEDED",
                actor_type="STAFF",
                actor_ref=ctx.principal.actor_ref,
                entity_type="callback_case",
                entity_ref=str(c.id),
                details={
                    "case_id": str(c.id),
                    "reason_code": body.reason_code,
                    "row_version": c.row_version,
                },
            ),
        )
    detail = await _detail(db, c)
    return JSONResponse(
        detail.model_dump(mode="json"), status_code=200 if transition == "C5" else 202
    )

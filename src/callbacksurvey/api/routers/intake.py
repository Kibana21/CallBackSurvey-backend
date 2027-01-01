"""Callback intake: API (machine) and manual synthetic (staff) channels (F002)."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from callbacksurvey.api.deps import (
    AuthzContext,
    DbDep,
    OrgDep,
    SourcePrincipal,
    _audit_separately,
    _route,
    require,
    require_source,
)
from callbacksurvey.api.schemas_cp02 import (
    CallbackReceipt,
    CallbackRequest,
    IntakeProgram,
    IntakeProgramList,
    ManualCallbackRequest,
)
from callbacksurvey.core.correlation import current_correlation_id
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.access.policy import decide
from callbacksurvey.modules.access.scope import ResourceScope
from callbacksurvey.modules.audit.writer import AuditEntry
from callbacksurvey.modules.configuration import service as configuration
from callbacksurvey.modules.intake.service import (
    Caller,
    Envelope,
    IntakeDeniedError,
    Outcome,
    submit,
)
from callbacksurvey.modules.sources import service as sources

router = APIRouter()


def _envelope(body: CallbackRequest) -> Envelope:
    return Envelope(
        external_reference_id=body.external_reference_id,
        program_code=body.program_code,
        market_code=body.market_code,
        survey_code=body.survey_code,
        phone_number=body.phone_number,
        variables=body.variables,
    )


def _response(outcome: Outcome) -> JSONResponse:
    r = outcome.receipt
    dto = CallbackReceipt(
        case_id=r.case_id,
        external_reference_id=r.external_reference_id,
        status=r.status,
        created_at=r.created_at,
    )
    return JSONResponse(dto.model_dump(mode="json"), status_code=outcome.http_status)


async def _denied(
    request: Request, db: DbDep, org: OrgDep, caller: Caller, exc: IntakeDeniedError
) -> ProblemError:
    await _audit_separately(
        db,
        org,
        AuditEntry(
            action="access.denied",
            outcome="DENIED",
            actor_type=caller.actor_type,
            actor_ref=caller.actor_ref,
            details={"reason": exc.reason, "method": request.method, "route": _route(request)},
        ),
    )
    return ProblemError(403, exc.code)


@router.post(
    "/api/v1/callback-requests",
    status_code=201,
    response_model=CallbackReceipt,
    responses={200: {"model": CallbackReceipt}},
)
async def submit_callback(
    request: Request,
    body: CallbackRequest,
    db: DbDep,
    org: OrgDep,
    principal: SourcePrincipal = require_source("callbacks.write"),
) -> JSONResponse:
    caller = Caller("API", "SOURCE", principal.actor_ref)
    try:
        outcome = await submit(
            db,
            organisation_id=org.organisation_id,
            source=principal.source,
            env=_envelope(body),
            caller=caller,
            keyring=request.app.state.keyring,
            writer=org.writer,
            correlation_id=current_correlation_id(),
            now=request.app.state.clock.now(),
        )
    except IntakeDeniedError as exc:
        raise await _denied(request, db, org, caller, exc) from None
    return _response(outcome)


@router.post(
    "/api/v1/manual-callback-requests",
    status_code=201,
    response_model=CallbackReceipt,
    responses={200: {"model": CallbackReceipt}},
)
async def submit_manual_callback(
    request: Request,
    body: ManualCallbackRequest,
    db: DbDep,
    ctx: AuthzContext = require("case.create"),
) -> JSONResponse:
    org = ctx.org
    caller = Caller("MANUAL", "STAFF", ctx.principal.actor_ref)
    async with db.session() as s:
        source = await sources.get_by_code(s, org.organisation_id, body.source_code)
    source_visible = (
        source is not None
        and source.source_type == "MANUAL"
        and decide(
            ctx.assignments,
            ctx.grants,
            "case.create",
            org.organisation_code,
            ResourceScope(
                org.organisation_code, source_code=body.source_code, required=("source_code",)
            ),
        ).allowed
    )
    if not source_visible or source is None:
        raise ProblemError(404, "NOT_FOUND")
    in_scope = decide(
        ctx.assignments,
        ctx.grants,
        "case.create",
        org.organisation_code,
        ResourceScope(
            org.organisation_code,
            market_code=body.market_code,
            program_code=body.program_code,
            source_code=body.source_code,
            required=("market_code", "program_code", "source_code"),
        ),
    ).allowed
    try:
        if not in_scope:
            raise IntakeDeniedError("PROGRAM_NOT_PERMITTED", "program_not_permitted")
        outcome = await submit(
            db,
            organisation_id=org.organisation_id,
            source=source,
            env=_envelope(body),
            caller=caller,
            keyring=request.app.state.keyring,
            writer=org.writer,
            correlation_id=current_correlation_id(),
            now=request.app.state.clock.now(),
            manual=True,
        )
    except IntakeDeniedError as exc:
        raise await _denied(request, db, org, caller, exc) from None
    return _response(outcome)


@router.get("/api/v1/manual-intake/programs", response_model=IntakeProgramList)
async def list_manual_intake_programs(
    db: DbDep, ctx: AuthzContext = require("case.create")
) -> IntakeProgramList:
    org = ctx.org
    async with db.session() as s:
        versions = await configuration.active_versions(s, org.organisation_id)
        manual_sources, _ = await sources.list_sources(
            s,
            org.organisation_id,
            scopes=None,
            active=True,
            source_type="MANUAL",
            after=None,
            limit=200,
        )
    items: list[IntakeProgram] = []
    for pv in versions:
        if not pv.manual_intake_allowed:
            continue
        eligible = [
            src.source_code
            for src in manual_sources
            if src.has_grant(pv.program_code, pv.market_code)
            and src.is_synthetic == pv.test_only
            and decide(
                ctx.assignments,
                ctx.grants,
                "case.create",
                org.organisation_code,
                ResourceScope(
                    org.organisation_code,
                    market_code=pv.market_code,
                    program_code=pv.program_code,
                    source_code=src.source_code,
                    required=("market_code", "program_code", "source_code"),
                ),
            ).allowed
        ]
        if eligible:
            items.append(
                IntakeProgram(
                    program_code=pv.program_code,
                    market_code=pv.market_code,
                    program_version_id=pv.id,
                    version_no=pv.version_no,
                    title=pv.title,
                    input_schema_hash=pv.input_schema_hash,
                    input_schema=pv.input_schema,
                    eligible_source_codes=eligible,
                )
            )
    return IntakeProgramList(items=items)

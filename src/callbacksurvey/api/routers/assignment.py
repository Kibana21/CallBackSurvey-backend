"""Survey selection at work (F005): simulator, case assignment and its explanation, bulk
re-check of waiting cases, and holding or withdrawing a published survey version.

Routers hold no business logic: every rule lives in `modules/assignment`, `modules/cases` and
the shared lifecycle service. Every operation is staff-only and authorised server-side.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from callbacksurvey.api.deps import AuthzContext, DbDep, enforce_resource_scope, require
from callbacksurvey.api.routers import cases as case_routes
from callbacksurvey.api.routers import configuration as shared
from callbacksurvey.api.schemas_cp03 import (
    AffectedCaseDto,
    AffectedCasePage,
    AssignmentDecisionDetailDto,
    AssignmentDecisionPage,
    AssignmentDecisionSummaryDto,
    AssignmentSimulationRequest,
    AssignmentSimulationResult,
    CaseAssignmentCommand,
    CaseAssignmentResult,
    HoldCommand,
    HoldReleaseCommand,
    PendingReevaluationCommand,
    PendingReevaluationItem,
    PendingReevaluationResult,
    SurveyVersionDetail,
    WithdrawCommand,
)
from callbacksurvey.core.correlation import current_correlation_id
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.core.pagination import MAX_LIMIT, decode_cursor, encode_cursor
from callbacksurvey.modules.access.policy import decide, granting_scopes
from callbacksurvey.modules.assignment import engine
from callbacksurvey.modules.assignment import service as selection
from callbacksurvey.modules.assignment.models import AssignmentDecision
from callbacksurvey.modules.audit.writer import AuditEntry
from callbacksurvey.modules.cases import service as cases
from callbacksurvey.modules.cases.models import CallbackCase
from callbacksurvey.modules.configuration import lifecycle
from callbacksurvey.modules.configuration.lifecycle import RULE_SET, SURVEY
from callbacksurvey.modules.configuration.models import AssignmentRuleVersion, Program
from callbacksurvey.modules.configuration.schema import validate_variables

router = APIRouter()
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
NO_STORE = {"Cache-Control": "no-store"}
BAD_CURSOR = [{"pointer": "/query/cursor", "code": "invalid_cursor"}]


# --- hold, release, withdraw (configuration-authoring.md §12) ---------------------------------


@router.post("/api/v1/survey-versions/{version_id}/hold", response_model=SurveyVersionDetail)
async def place_survey_version_hold(
    request: Request,
    version_id: uuid.UUID,
    body: HoldCommand,
    db: DbDep,
    ctx: AuthzContext = require("survey.activate"),
) -> Any:
    await shared._visible(request, db, ctx, SURVEY, version_id, "survey.activate")
    async with db.unit_of_work() as s:
        loc = await lifecycle.place_hold(
            shared._context(request, ctx, s), version_id, body.reason_code, body.comment
        )
    return await shared._reload(db, ctx, loc)


@router.post(
    "/api/v1/survey-versions/{version_id}/hold/release", response_model=SurveyVersionDetail
)
async def release_survey_version_hold(
    request: Request,
    version_id: uuid.UUID,
    body: HoldReleaseCommand,
    db: DbDep,
    ctx: AuthzContext = require("survey.activate"),
) -> Any:
    await shared._visible(request, db, ctx, SURVEY, version_id, "survey.activate")
    async with db.unit_of_work() as s:
        loc = await lifecycle.release_hold(
            shared._context(request, ctx, s), version_id, body.comment
        )
    return await shared._reload(db, ctx, loc)


@router.post("/api/v1/survey-versions/{version_id}/withdraw", response_model=SurveyVersionDetail)
async def withdraw_survey_version(
    request: Request,
    version_id: uuid.UUID,
    body: WithdrawCommand,
    db: DbDep,
    ctx: AuthzContext = require("survey.activate"),
) -> Any:
    await shared._visible(request, db, ctx, SURVEY, version_id, "survey.activate")
    async with db.unit_of_work() as s:
        loc = await lifecycle.withdraw(
            shared._context(request, ctx, s),
            version_id,
            body.expected_row_version,
            body.reason_code,
            body.comment,
        )
    return await shared._reload(db, ctx, loc)


@router.get("/api/v1/survey-versions/{version_id}/affected-cases", response_model=AffectedCasePage)
async def list_survey_version_affected_cases(
    version_id: uuid.UUID,
    db: DbDep,
    ctx: AuthzContext = require("case.read"),
    cursor: str | None = None,
    limit: Limit = 25,
    has_attempt: bool | None = None,
) -> AffectedCasePage:
    """Ids and controlled codes only, and only cases inside the caller's own case scope."""
    cur = decode_cursor(cursor, ("t", "i", "f"))
    after: tuple[datetime, uuid.UUID] | None = None
    if cur is not None:
        try:
            if cur["f"] != str(has_attempt):
                raise ValueError
            after = (datetime.fromisoformat(cur["t"]), uuid.UUID(cur["i"]))
        except (ValueError, TypeError):
            raise ProblemError(422, "VALIDATION_FAILED", errors=BAD_CURSOR) from None
    scopes = granting_scopes(ctx.assignments, ctx.grants, "case.read", ctx.org.organisation_code)
    async with db.session() as s:
        if await lifecycle.locate(s, ctx.org.organisation_id, SURVEY, version_id) is None:
            raise ProblemError(404, "NOT_FOUND")
        rows, more = await cases.affected_cases(
            s,
            ctx.org.organisation_id,
            version_id,
            scopes=scopes,
            has_attempt=has_attempt,
            after=after,
            limit=limit,
        )
    nxt = (
        encode_cursor(
            {
                "t": rows[-1][0].created_at.isoformat(),
                "i": str(rows[-1][0].id),
                "f": str(has_attempt),
            }
        )
        if more and rows
        else None
    )
    return AffectedCasePage(
        items=[
            AffectedCaseDto(
                case_id=c.id,
                status=c.status,
                program_code=c.program_code,
                market_code=c.market_code,
                assignment_id=a.id,
                assigned_at=a.effective_at,
                has_attempt=attempted,
            )
            for c, a, attempted in rows
        ],
        next_cursor=nxt,
    )


# --- simulator (§6.6) -------------------------------------------------------------------------


@router.post("/api/v1/assignment-simulations", response_model=AssignmentSimulationResult)
async def simulate_assignment(
    request: Request,
    body: AssignmentSimulationRequest,
    db: DbDep,
    ctx: AuthzContext = require("assignment.simulate"),
) -> Any:
    """Nothing is stored, no case is created, the body is never logged and nothing is audited.
    The same engine as intake runs; it reads configuration only."""
    async with db.session() as s:
        loc = await lifecycle.locate(s, ctx.org.organisation_id, RULE_SET, body.rule_set_version_id)
        if loc is None or await selection.program_version(s, body.program_version_id) is None:
            raise ProblemError(404, "NOT_FOUND")
    await enforce_resource_scope(request, db, ctx, "assignment.simulate", shared.scope_of(ctx, loc))
    rule = loc.version
    assert isinstance(rule, AssignmentRuleVersion)  # noqa: S101
    if rule.program_version_id != body.program_version_id:
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/rule_set_version_id", "code": "not_for_program_version"}],
        )
    errors = validate_variables(loc.program_version.input_schema, body.variables)
    if errors:
        raise ProblemError(422, "VALIDATION_FAILED", errors=errors)
    async with db.session() as s:
        try:
            evaluation = await selection.evaluate(
                s,
                ctx.org.organisation_id,
                body.program_version_id,
                body.variables,
                is_synthetic=True,
                requested_survey_code=body.requested_survey_code,
                rule_version=rule,
                simulate=True,
            )
        except ProblemError:
            raise
        except Exception:
            # A draft may be incomplete; say so instead of failing.
            raise ProblemError(
                422,
                "VALIDATION_FAILED",
                errors=[{"pointer": "/rule_set_version_id", "code": "rules_not_valid"}],
            ) from None
    trace = evaluation.trace
    return JSONResponse(
        AssignmentSimulationResult(
            trigger="SIMULATION",
            evaluated_at=request.app.state.clock.now(),
            program_version_id=body.program_version_id,
            rule_set_version_id=rule.id,
            rule_set_version_no=rule.version_no,
            rule_set_state=rule.state,
            requested_survey_code=body.requested_survey_code,
            derived_facts=trace.derived_facts,
            rules=trace.rules,
            outcome=trace.outcome,
            missing_fields=trace.missing_fields,
            would_remain_pending=trace.outcome["kind"] == engine.PENDING,
            expected_sections=evaluation.expected_sections,
        ).model_dump(mode="json"),
        headers=NO_STORE,
    )


# --- case assignment and its explanation (§6.5, §6.7) -----------------------------------------


def _summary(d: AssignmentDecision, numbers: dict[uuid.UUID, int]) -> dict[str, Any]:
    return {
        "decision_id": d.id,
        "case_id": d.case_id,
        "sequence": d.sequence,
        "trigger": d.trigger,
        "evaluated_at": d.evaluated_at,
        "program_version_id": d.program_version_id,
        "rule_set_version_id": d.assignment_rule_version_id,
        "rule_set_version_no": numbers.get(d.assignment_rule_version_id)
        if d.assignment_rule_version_id
        else None,
        "assignment_id": d.case_assignment_id,
        "actor_type": d.actor_type,
        "actor_ref": d.actor_ref,
        "reason_code": d.reason_code,
        "outcome": d.summary.get("outcome"),
        "rules": d.summary.get("rules", []),
    }


@router.post("/api/v1/callback-cases/{case_id}/assignment", response_model=CaseAssignmentResult)
async def assign_case(
    request: Request,
    case_id: uuid.UUID,
    body: CaseAssignmentCommand,
    db: DbDep,
    ctx: AuthzContext = require("case.reassign"),
) -> Any:
    await case_routes._case_in_scope(request, db, ctx, case_id, "case.reassign")
    if body.mode == "REEVALUATE" and body.survey_code is not None:
        raise ProblemError(
            422, "VALIDATION_FAILED", errors=[{"pointer": "/survey_code", "code": "not_allowed"}]
        )
    org_code = ctx.org.organisation_code

    def in_scope(c: CallbackCase) -> bool:
        return decide(
            ctx.assignments,
            ctx.grants,
            "case.reassign",
            org_code,
            case_routes._resource(org_code, c),
        ).allowed

    async with db.unit_of_work() as s:
        result = await selection.assign(
            s,
            organisation_id=ctx.org.organisation_id,
            case_id=case_id,
            mode=body.mode,
            survey_code=body.survey_code,
            reason_code=body.reason_code,
            expected_row_version=body.expected_row_version,
            actor=cases.Actor("STAFF", ctx.principal.actor_ref),
            keyring=request.app.state.keyring,
            correlation_id=current_correlation_id(),
            now=request.app.state.clock.now(),
            in_scope=in_scope,
        )
        await ctx.org.writer.append(
            s,
            AuditEntry(
                action=result.audit_action,
                outcome="SUCCEEDED",
                actor_type="STAFF",
                actor_ref=ctx.principal.actor_ref,
                entity_type="callback_case",
                entity_ref=str(case_id),
                details=result.audit_details,
            ),
        )
        numbers = await selection.rule_version_numbers(
            s,
            {result.decision.assignment_rule_version_id}
            if result.decision.assignment_rule_version_id
            else set(),
        )
        decision = _summary(result.decision, numbers)
        status = await selection.pinned_status(s, case_id)
        case = result.case
    detail = await case_routes._detail(db, case)
    return CaseAssignmentResult(case=detail, decision=decision, pinned_survey_version_status=status)


@router.get(
    "/api/v1/callback-cases/{case_id}/assignment-decisions",
    response_model=AssignmentDecisionPage,
)
async def list_case_assignment_decisions(
    request: Request,
    case_id: uuid.UUID,
    db: DbDep,
    ctx: AuthzContext = require("case.read"),
    cursor: str | None = None,
    limit: Limit = 25,
) -> Any:
    """Why this survey: summaries only. No input value and no condition-level result."""
    c = await case_routes._case_in_scope(request, db, ctx, case_id, "case.read")
    cur = decode_cursor(cursor, ("s",))
    before: int | None = None
    if cur is not None:
        if not isinstance(cur["s"], int):
            raise ProblemError(422, "VALIDATION_FAILED", errors=BAD_CURSOR)
        before = cur["s"]
    async with db.session() as s:
        rows, more = await selection.decisions(s, case_id, before=before, limit=limit)
        numbers = await selection.rule_version_numbers(
            s, {r.assignment_rule_version_id for r in rows if r.assignment_rule_version_id}
        )
        status = await selection.pinned_status(s, case_id)
        attempted = await cases.has_any_attempt(s, case_id)
        surveys = await selection.selectable_surveys(
            s, ctx.org.organisation_id, c.program_version_id
        )
    return AssignmentDecisionPage(
        items=[AssignmentDecisionSummaryDto(**_summary(r, numbers)) for r in rows],
        next_cursor=encode_cursor({"s": rows[-1].sequence}) if more and rows else None,
        pinned_survey_version_status=status,
        has_attempt=attempted,
        selectable_surveys=surveys,
    )


@router.get(
    "/api/v1/callback-cases/{case_id}/assignment-decisions/{decision_id}", response_model=None
)
async def get_case_assignment_decision_detail(
    request: Request,
    case_id: uuid.UUID,
    decision_id: uuid.UUID,
    db: DbDep,
    ctx: AuthzContext = require("case.read_context"),
) -> JSONResponse:
    """Protected detail. The view is audited and committed before anything is returned."""
    await case_routes._case_in_scope(request, db, ctx, case_id, "case.read_context")
    async with db.session() as s:
        d = await selection.decision(s, case_id, decision_id)
        if d is None:
            raise ProblemError(404, "NOT_FOUND")
        numbers = await selection.rule_version_numbers(
            s, {d.assignment_rule_version_id} if d.assignment_rule_version_id else set()
        )
    try:
        async with db.unit_of_work() as s:
            await ctx.org.writer.append(
                s,
                AuditEntry(
                    action="case.assignment_detail_viewed",
                    outcome="SUCCEEDED",
                    actor_type="STAFF",
                    actor_ref=ctx.principal.actor_ref,
                    entity_type="callback_case",
                    entity_ref=str(case_id),
                    details={"case_id": str(case_id), "decision_id": str(decision_id)},
                ),
            )
    except Exception:
        raise ProblemError(503, "DEPENDENCY_UNAVAILABLE", headers=NO_STORE) from None
    dto = AssignmentDecisionDetailDto(
        **{
            **_summary(d, numbers),
            "rules": d.detail.get("rules", []),
            "derived_facts": d.detail.get("derived_facts", []),
            "expected_sections": d.detail.get("expected_sections", []),
        }
    )
    return JSONResponse(dto.model_dump(mode="json"), headers=NO_STORE)


@router.post(
    "/api/v1/programs/{program_id}/pending-case-reevaluations",
    response_model=PendingReevaluationResult,
)
async def reevaluate_pending_cases(
    request: Request,
    program_id: uuid.UUID,
    body: PendingReevaluationCommand,
    db: DbDep,
    ctx: AuthzContext = require("case.reassign"),
) -> PendingReevaluationResult:
    """Explicit, bounded and synchronous (RS-5): each case in its own transaction with its own
    decision, case event and audit row. Never runs on publish; no worker is involved."""
    async with db.session() as s:
        program = await s.get(Program, program_id)
    if program is None or program.organisation_id != ctx.org.organisation_id:
        raise ProblemError(404, "NOT_FOUND")
    org_code = ctx.org.organisation_code
    scopes = granting_scopes(ctx.assignments, ctx.grants, "case.reassign", org_code)
    async with db.session() as s:
        ids, more = await cases.pending_cases(
            s,
            ctx.org.organisation_id,
            program.program_code,
            program.market_code,
            scopes=scopes,
            limit=body.limit,
        )

    def in_scope(c: CallbackCase) -> bool:
        return decide(
            ctx.assignments,
            ctx.grants,
            "case.reassign",
            org_code,
            case_routes._resource(org_code, c),
        ).allowed

    items: list[PendingReevaluationItem] = []
    for case_id in ids:
        try:
            async with db.unit_of_work() as s:
                waiting = await cases.get_case(s, ctx.org.organisation_id, case_id)
                if waiting is None or waiting.status != "PENDING_ASSIGNMENT":
                    raise ProblemError(409, "INVALID_STATE_TRANSITION")
                result = await selection.assign(
                    s,
                    organisation_id=ctx.org.organisation_id,
                    case_id=case_id,
                    mode="REEVALUATE",
                    survey_code=None,
                    reason_code=body.reason_code,
                    expected_row_version=None,
                    actor=cases.Actor("STAFF", ctx.principal.actor_ref),
                    keyring=request.app.state.keyring,
                    correlation_id=current_correlation_id(),
                    now=request.app.state.clock.now(),
                    in_scope=in_scope,
                )
                await ctx.org.writer.append(
                    s,
                    AuditEntry(
                        action=result.audit_action,
                        outcome="SUCCEEDED",
                        actor_type="STAFF",
                        actor_ref=ctx.principal.actor_ref,
                        entity_type="callback_case",
                        entity_ref=str(case_id),
                        details=result.audit_details,
                    ),
                )
                outcome = result.decision.summary.get("outcome", {})
                items.append(
                    PendingReevaluationItem(
                        case_id=case_id,
                        decision_id=result.decision.id,
                        outcome=result.decision.outcome,
                        survey_code=outcome.get("survey_code")
                        if result.decision.outcome == "ASSIGNED"
                        else None,
                        pending_reason=result.decision.pending_reason,
                    )
                )
        except ProblemError as exc:
            if exc.status not in (404, 409):
                raise
            items.append(
                PendingReevaluationItem(
                    case_id=case_id,
                    decision_id=None,
                    outcome="SKIPPED_CONCURRENT_CHANGE",
                    survey_code=None,
                    pending_reason=None,
                )
            )
    return PendingReevaluationResult(
        evaluated=sum(1 for i in items if i.outcome != "SKIPPED_CONCURRENT_CHANGE"),
        assigned=sum(1 for i in items if i.outcome == "ASSIGNED"),
        still_pending=sum(1 for i in items if i.outcome == "PENDING"),
        items=items,
        more_remaining=more,
    )

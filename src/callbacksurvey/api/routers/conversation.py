"""Synthetic conversation tests and workflow reads (CP-04E; contract 0.5.0,
cp04-api-and-tool-contracts.md §2).

Three access tiers, existing permissions only (owner decision D4-05 as refined):
  Test      `call.test`     run a test; the conversation and the plain summary; own tests only
  Flow      `survey.read`   the business-readable conversation flow of a survey version
  Advanced  `config.admin`  canonical workflow JSON, provider-safe contexts, generated prompts,
                            delivery mode, raw tool calls, the technical trace

Every operation is enforced on the server. A test belongs to the person who started it: another
person's test is 404 unless the reader holds the advanced permission. Nothing here can touch a
case, an attempt or the outbox. Request bodies are never logged. Every response is `no-store`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from callbacksurvey.api.deps import (
    AuthzContext,
    DbDep,
    audit_denial,
    enforce_resource_scope,
    require,
)
from callbacksurvey.api.routers import configuration as shared
from callbacksurvey.api.routers.configuration import Cursor, Limit
from callbacksurvey.api.schemas_cp04 import (
    ConversationTestStart,
    CustomerTurn,
    DeliveryMode,
    EndTest,
    TestToolCall,
)
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.core.pagination import decode_cursor, encode_cursor
from callbacksurvey.modules.access.policy import decide
from callbacksurvey.modules.access.scope import ResourceScope
from callbacksurvey.modules.audit.writer import AuditEntry
from callbacksurvey.modules.configuration import lifecycle
from callbacksurvey.modules.configuration.lifecycle import SURVEY
from callbacksurvey.modules.configuration.models import (
    AssignmentRuleVersion,
    ProgramVersion,
    Survey,
    SurveyVersion,
)
from callbacksurvey.modules.conversation import context as contexts
from callbacksurvey.modules.conversation import engine as engines
from callbacksurvey.modules.conversation import interface, service, views
from callbacksurvey.modules.conversation.models import SurveyRun, SurveyRunEvent

router = APIRouter()
BASE = "/api/v1/conversation-tests"
NO_STORE = {"Cache-Control": "no-store"}
TEST, FLOW, ADVANCED = "call.test", "survey.read", "config.admin"
STATE_LABELS = {
    "DRAFT": "Draft",
    "STAGING": "Draft",
    "PENDING_APPROVAL": "Waiting for approval",
    "APPROVED": "Approved",
    "ACTIVE": "Live",
    "SUPERSEDED": "Replaced",
    "REJECTED": "Rejected",
    "WITHDRAWN": "Withdrawn",
    "ARCHIVED": "Archived",
}


def _ok(body: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(_plain(body), status_code=status, headers=NO_STORE)


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if isinstance(value, uuid.UUID):
        return str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat().replace("+00:00", "Z")
    return value


def _rc(request: Request, ctx: AuthzContext, session: Any) -> service.RunContext:
    return service.RunContext(
        session=session,
        organisation_id=ctx.org.organisation_id,
        actor_type="STAFF",
        actor_ref=ctx.principal.actor_ref,
        writer=ctx.org.writer,
        now=request.app.state.clock.now(),
        keyring=request.app.state.keyring,
        specs_path=request.app.state.settings.callbacksurvey_specs_path,
    )


def _market(ctx: AuthzContext, market_code: str) -> ResourceScope:
    return ResourceScope(
        ctx.org.organisation_code, market_code=market_code, required=("market_code",)
    )


def _has(ctx: AuthzContext, permission: str, resource: ResourceScope | None = None) -> bool:
    return decide(
        ctx.assignments, ctx.grants, permission, ctx.org.organisation_code, resource
    ).allowed


async def _advanced(request: Request, db: DbDep, ctx: AuthzContext) -> None:
    """The advanced permission, for a member of an operation that is otherwise Test tier."""
    if not _has(ctx, ADVANCED):
        await audit_denial(request, db, ctx, ADVANCED, "no_grant")
        raise ProblemError(403, "PERMISSION_DENIED")


async def _survey_of(session: Any, ctx: AuthzContext, run: SurveyRun) -> tuple[Any, Any]:
    version = await session.get(SurveyVersion, run.survey_version_id)
    survey = await session.get(Survey, version.survey_id) if version else None
    if version is None or survey is None or survey.organisation_id != ctx.org.organisation_id:
        raise ProblemError(404, "NOT_FOUND")
    return survey, version


async def _survey_info(session: Any, version: SurveyVersion) -> dict[str, Any]:
    return {
        "title": version.title,
        "version_no": version.version_no,
        "status_label": STATE_LABELS.get(version.state, "Draft"),
        "test_only": bool(version.test_only),
        "operational_use": await lifecycle.availability(session, version)
        if version.state in ("ACTIVE", "SUPERSEDED", "WITHDRAWN")
        else "NOT_PUBLISHED",
    }


async def _visible_run(
    request: Request, db: DbDep, ctx: AuthzContext, test_id: uuid.UUID, permission: str
) -> None:
    """A synthetic test the caller may open: in scope, and their own unless they hold the
    advanced permission. Absent, out of scope and somebody else's are all 404."""
    async with db.session() as s:
        run = await s.get(SurveyRun, test_id)
        if (
            run is None
            or run.organisation_id != ctx.org.organisation_id
            or run.run_kind != "PLAYGROUND"
        ):
            raise ProblemError(404, "NOT_FOUND")
        survey, _version = await _survey_of(s, ctx, run)
    scope = _market(ctx, survey.market_code)
    if permission == TEST:
        await enforce_resource_scope(request, db, ctx, TEST, scope)
    if run.created_by != ctx.principal.actor_ref and not _has(ctx, ADVANCED):
        await audit_denial(request, db, ctx, permission, "not_owner")
        raise ProblemError(404, "NOT_FOUND")


async def _turn(
    rc: service.RunContext, loaded: service.Loaded, happened: dict[str, Any] | None = None
) -> dict[str, Any]:
    version = await rc.session.get(SurveyVersion, loaded.run.survey_version_id)
    assert version is not None  # noqa: S101 - foreign key
    out = views.turn(
        loaded.run.id,
        loaded.engine,
        loaded.state,
        loaded.values,
        loaded.directive,
        survey=await _survey_info(rc.session, version),
        happened=happened,
    )
    out["flow_path"] = views.path(loaded.engine, loaded.state)
    out["version_unavailable_during_run"] = bool(loaded.run.version_unavailable_during_run)
    return out


# ----------------------------------------------------------------------------- Test tier


@router.get(BASE)
async def list_conversation_tests(
    request: Request,
    db: DbDep,
    ctx: AuthzContext = require(TEST),
    cursor: Cursor = None,
    limit: Limit = 25,
) -> Any:
    """The caller's own tests, newest first."""
    cur = decode_cursor(cursor, ("t", "i"))
    before = None
    if cur is not None:
        try:
            before = (datetime.fromisoformat(cur["t"]), uuid.UUID(cur["i"]))
        except (ValueError, TypeError):
            raise ProblemError(
                422, "VALIDATION_FAILED", errors=[{"pointer": "/cursor", "code": "format"}]
            ) from None
    async with db.session() as s:
        rc = _rc(request, ctx, s)
        rows = await service.list_runs(
            rc, created_by=ctx.principal.actor_ref, limit=limit + 1, before=before
        )
        items = []
        for run in rows[:limit]:
            version = await s.get(SurveyVersion, run.survey_version_id)
            ending = None
            if run.end_reason is not None:
                ending = views.END_LABELS.get(run.end_reason, "Ended")
            items.append(
                {
                    "test_id": run.id,
                    "survey": {
                        "title": version.title if version else "",
                        "version_no": version.version_no if version else 0,
                    },
                    "started_at": run.started_at,
                    "ended": run.ended_at is not None,
                    "how_it_ended_label": ending,
                }
            )
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_cursor = encode_cursor({"t": last.created_at.isoformat(), "i": str(last.id)})
    return _ok({"items": items, "next_cursor": next_cursor})


async def _saved_example(session: Any, program_version_id: uuid.UUID, example_id: str) -> Any:
    """A synthetic customer saved as a test example of the program's live survey selection."""
    rules = (
        await session.execute(
            select(AssignmentRuleVersion).where(
                AssignmentRuleVersion.program_version_id == program_version_id,
                AssignmentRuleVersion.state == "ACTIVE",
            )
        )
    ).scalar_one_or_none()
    for scenario in (rules.test_scenarios if rules is not None else None) or []:
        if scenario.get("scenario_id") == example_id and isinstance(
            scenario.get("variables"), dict
        ):
            return scenario["variables"]
    raise ProblemError(
        422,
        "VALIDATION_FAILED",
        errors=[{"pointer": "/customer/saved_example_id", "code": "unknown_example"}],
    )


@router.post(BASE)
async def start_conversation_test(
    request: Request,
    body: ConversationTestStart,
    db: DbDep,
    ctx: AuthzContext = require(TEST),
) -> Any:
    """Start a synthetic test. Only the survey version and the customer are required; every
    technical value has a platform default (step by step)."""
    await shared._visible(request, db, ctx, SURVEY, body.survey_version_id, TEST)
    settings = body.advanced
    if settings is not None:
        await _advanced(request, db, ctx)
    async with db.unit_of_work() as s:
        rc = _rc(request, ctx, s)
        version = await s.get(SurveyVersion, body.survey_version_id)
        assert version is not None  # noqa: S101 - just checked
        if body.program_version_id is None:
            program_version = await interface.default_program_version(
                s, ctx.org.organisation_id, version
            )
        else:
            found = await s.get(ProgramVersion, body.program_version_id)
            if found is None:
                raise ProblemError(
                    422,
                    "VALIDATION_FAILED",
                    errors=[{"pointer": "/program_version_id", "code": "unknown_version"}],
                )
            program_version = found
        variables = body.customer.variables
        if variables is None:
            variables = await _saved_example(
                s, program_version.id, str(body.customer.saved_example_id)
            )
        try:
            loaded, created = await service.start_test_run(
                rc,
                version.id,
                program_version.id,
                variables,
                delivery_mode=settings.delivery_mode if settings else service.DEFAULT_MODE,
                client_request_id=body.client_request_id,
                context_budget_tokens=settings.context_budget_tokens if settings else None,
                fallback_to_step_by_step=bool(settings and settings.fallback_to_step_by_step),
            )
        except ProblemError as exc:
            if exc.code == "VALIDATION_FAILED" and exc.errors:
                exc.errors = [
                    {**e, "pointer": "/customer/variables" + str(e.get("pointer", ""))}
                    if not str(e.get("pointer", "")).startswith(("/customer", "/delivery_mode"))
                    else e
                    for e in exc.errors
                ]
            raise
        out = await _turn(rc, loaded)
        if settings is not None:
            out["advanced"] = {
                "requested_delivery_mode": loaded.run.requested_delivery_mode,
                "delivery_mode": loaded.run.delivery_mode,
                "fell_back": loaded.run.requested_delivery_mode != loaded.run.delivery_mode,
            }
    return _ok(out, 201 if created else 200)


@router.get(BASE + "/{test_id}")
async def get_conversation_test(
    request: Request, test_id: uuid.UUID, db: DbDep, ctx: AuthzContext = require(TEST)
) -> Any:
    await _visible_run(request, db, ctx, test_id, TEST)
    async with db.unit_of_work() as s:
        rc = _rc(request, ctx, s)
        return _ok(await _turn(rc, await service.read(rc, test_id)))


@router.post(BASE + "/{test_id}/turns")
async def send_customer_turn(
    request: Request,
    test_id: uuid.UUID,
    body: CustomerTurn,
    db: DbDep,
    ctx: AuthzContext = require(TEST),
) -> Any:
    """The simulated customer's reply. It becomes exactly the tool call an agent would make and
    goes through the same dispatcher. Idempotent by turn token: the same reply again returns
    what it did with the CURRENT turn; a different reply to a turn that has passed is 409
    `STALE_TURN`. Nothing is ever answered twice."""
    await _visible_run(request, db, ctx, test_id, TEST)
    reply = body.reply.model_dump(exclude_none=True)
    async with db.unit_of_work() as s:
        rc = _rc(request, ctx, s)
        loaded = await service.read(rc, test_id)
        current = engines.turn_token(loaded.state)
        if body.turn_token != current:
            seen = await s.scalar(
                select(SurveyRunEvent.id).where(
                    SurveyRunEvent.run_id == test_id,
                    SurveyRunEvent.call_id == views.call_id_for(body.turn_token, reply),
                    SurveyRunEvent.result == "ACCEPTED",
                )
            )
            if seen is None:
                raise ProblemError(409, "STALE_TURN", extra={"current": await _turn(rc, loaded)})
            repeat = {"accepted": True, "label": "Already received", "repeated": True}
            return _ok(await _turn(rc, loaded, repeat))
        if loaded.state["ended"] is not None:
            raise ProblemError(409, "TEST_ENDED")
        kind, action, reason = views.action_for(loaded.engine, loaded.directive, reply, current)
        if kind == "NOT_ACCEPTED" or action is None:
            return _ok(await _turn(rc, loaded, {"accepted": False, "reason": reason}))
        if kind == "CHANNEL":
            result = await service.channel_event(rc, test_id, action["event"])
        else:
            result = await service.dispatch(rc, test_id, action)
        after = await service.load(rc, test_id)
        after.directive = result["directive"]
        return _ok(await _turn(rc, after, views.happened(result)))


@router.post(BASE + "/{test_id}/end")
async def end_conversation_test(
    request: Request,
    test_id: uuid.UUID,
    body: EndTest,
    db: DbDep,
    ctx: AuthzContext = require(TEST),
) -> Any:
    """The tester ends the test. Ending a test that has already ended changes nothing."""
    await _visible_run(request, db, ctx, test_id, TEST)
    async with db.unit_of_work() as s:
        rc = _rc(request, ctx, s)
        loaded = await service.read(rc, test_id)
        if loaded.state["ended"] is None:
            await service.channel_event(rc, test_id, "END_TEST")
            loaded = await service.load(rc, test_id)
        return _ok(await _turn(rc, loaded))


async def _audit_read(rc: service.RunContext, action: str, ref: str, details: Any) -> None:
    await rc.writer.append(
        rc.session,
        AuditEntry(
            action=action,
            outcome="SUCCEEDED",
            actor_type="STAFF",
            actor_ref=rc.actor_ref,
            entity_type="survey_run" if action.startswith("conversation.run") else "survey_version",
            entity_ref=ref,
            details=details,
        ),
    )


@router.get(BASE + "/{test_id}/summary")
async def get_conversation_test_summary(
    request: Request, test_id: uuid.UUID, db: DbDep, ctx: AuthzContext = require(TEST)
) -> Any:
    """Business-readable: titles and labels only. Contains the customer's answers, so the read
    is audited. A verification answer is never included."""
    await _visible_run(request, db, ctx, test_id, TEST)
    async with db.unit_of_work() as s:
        rc = _rc(request, ctx, s)
        loaded = await service.read(rc, test_id)
        await _audit_read(
            rc,
            "conversation.run.viewed_protected",
            str(test_id),
            {"run_id": str(test_id), "view": "SUMMARY"},
        )
        return _ok(views.summary(loaded.engine, loaded.state, loaded.values))


# ----------------------------------------------------------------------------- Flow tier


@router.get("/api/v1/survey-versions/{version_id}/conversation-flow")
async def get_survey_conversation_flow(
    request: Request,
    version_id: uuid.UUID,
    db: DbDep,
    ctx: AuthzContext = require(FLOW),
    program_version_id: Annotated[uuid.UUID | None, Query()] = None,
) -> Any:
    """The conversation flow in business terms: titles, sentences and counts. No identifier,
    JSON of the snapshot, prompt or customer value. The same for every customer."""
    await shared._visible(request, db, ctx, SURVEY, version_id, FLOW)
    async with db.unit_of_work() as s:
        stored = await interface.workflow_snapshot(
            s,
            ctx.org.organisation_id,
            version_id,
            program_version_id,
            now=request.app.state.clock.now(),
            specs_path=request.app.state.settings.callbacksurvey_specs_path,
        )
        return _ok(contexts.render_outline(stored.document))


# ----------------------------------------------------------------------------- Advanced tier


@router.get("/api/v1/survey-versions/{version_id}/workflow-snapshot")
async def get_survey_workflow_snapshot(
    request: Request,
    version_id: uuid.UUID,
    db: DbDep,
    ctx: AuthzContext = require(ADVANCED),
    program_version_id: Annotated[uuid.UUID | None, Query()] = None,
    view: Annotated[Literal["CANONICAL", "PROVIDER"], Query()] = "CANONICAL",
    output: Annotated[Literal["json", "prompt"], Query(alias="format")] = "json",
    mode: Annotated[DeliveryMode, Query()] = "FULL_WORKFLOW",
    release: Annotated[Literal["BEFORE_VERIFICATION", "VERIFIED"], Query()] = (
        "BEFORE_VERIFICATION"
    ),
) -> Any:
    """The complete workflow of a survey version, for authorised technical staff.

    `view=CANONICAL` (JSON only): the internal compiled workflow. Configuration only: no
    customer value and no reference answer. Never given to a model.
    `view=PROVIDER`: the provider-safe context of the chosen delivery mode for no particular
    customer, before verification or as it stands once verification has passed, as JSON or as
    the readable prompt. `format=prompt` always gives the provider-safe form."""
    await shared._visible(request, db, ctx, SURVEY, version_id, ADVANCED)
    provider = view == "PROVIDER" or output == "prompt"
    async with db.unit_of_work() as s:
        rc = _rc(request, ctx, s)
        stored = await interface.workflow_snapshot(
            s,
            ctx.org.organisation_id,
            version_id,
            program_version_id,
            now=rc.now,
            specs_path=rc.specs_path,
        )
        await _audit_read(
            rc,
            "conversation.snapshot.exported",
            str(version_id),
            {
                "survey_version_id": str(version_id),
                "program_version_id": str(stored.program_version_id),
                "snapshot_hash": stored.snapshot_hash,
                "format": f"{'PROVIDER' if provider else 'CANONICAL'}:{output}",
            },
        )
        if not provider:
            return _ok(
                {
                    "view": "CANONICAL",
                    "snapshot_hash": stored.snapshot_hash,
                    "size": contexts.measure(stored.document),
                    "token_count_is_estimate": True,
                    "snapshot": stored.document,
                }
            )
        program_version = await s.get(ProgramVersion, stored.program_version_id)
        assert program_version is not None  # noqa: S101 - foreign key
        engine = interface.sample_engine(
            stored.document, program_version.input_schema, program_version.program_document
        )
        document = contexts.sample_context(engine, mode=mode, verified=release == "VERIFIED")
    return _ok(_context_body(document, output, stored.snapshot_hash, release))


def _context_body(
    document: dict[str, Any], output: str, snapshot_hash: str, release: str | None = None
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "view": "PROVIDER",
        "delivery_mode": document["delivery_mode"],
        "kind": document["kind"],
        "snapshot_hash": snapshot_hash,
        "context_hash": document["context_hash"],
        "token_count_is_estimate": True,
    }
    if release is not None:
        body["release"] = release
    if output == "prompt":
        prompt = contexts.render_prompt(document)
        body["size"] = {"characters": len(prompt), "approx_tokens": (len(prompt) + 3) // 4}
        body["prompt"] = prompt
    else:
        body["size"] = {
            "characters": document["size"]["characters"],
            "approx_tokens": document["size"]["approx_tokens"],
        }
        body["context"] = document
    return body


@router.get(BASE + "/{test_id}/trace")
async def get_conversation_test_trace(
    request: Request, test_id: uuid.UUID, db: DbDep, ctx: AuthzContext = require(ADVANCED)
) -> Any:
    """The ordered technical events of a test and every revision of every response."""
    await _visible_run(request, db, ctx, test_id, ADVANCED)
    async with db.unit_of_work() as s:
        rc = _rc(request, ctx, s)
        loaded = await service.load(rc, test_id)
        await _audit_read(
            rc,
            "conversation.run.viewed_protected",
            str(test_id),
            {"run_id": str(test_id), "view": "TRACE"},
        )
        return _ok(
            {
                "test_id": test_id,
                "snapshot_hash": loaded.run.snapshot_hash,
                "requested_delivery_mode": loaded.run.requested_delivery_mode,
                "delivery_mode": loaded.run.delivery_mode,
                "status": loaded.run.status,
                "conversation_disposition": loaded.run.conversation_disposition,
                "end_reason": loaded.run.end_reason,
                "verification_status": loaded.run.verification_status,
                "events": views.trace(loaded.engine, await service.events(rc, test_id)),
                "responses": views.responses(loaded.engine, await service.revisions(rc, test_id)),
            }
        )


@router.get(BASE + "/{test_id}/context")
async def get_conversation_test_context(
    request: Request,
    test_id: uuid.UUID,
    db: DbDep,
    ctx: AuthzContext = require(ADVANCED),
    mode: Annotated[DeliveryMode | None, Query()] = None,
    kind: Annotated[Literal["SESSION_START", "UPDATE"], Query()] = "SESSION_START",
    output: Annotated[Literal["json", "prompt"], Query(alias="format")] = "json",
    budget_tokens: Annotated[int | None, Query(ge=1, le=10_000_000)] = None,
) -> Any:
    """The provider-safe context the backend would build NOW for this test in the given mode:
    exactly what a model would receive. Read only: it changes nothing about the test."""
    await _visible_run(request, db, ctx, test_id, ADVANCED)
    async with db.unit_of_work() as s:
        rc = _rc(request, ctx, s)
        try:
            document = await service.context(
                rc, test_id, mode=mode, kind=kind, release=True, budget_tokens=budget_tokens
            )
        except contexts.ContextBudgetExceededError as exc:
            raise ProblemError(
                409,
                "CONTEXT_BUDGET_EXCEEDED",
                extra={
                    "delivery_mode": exc.mode,
                    "characters": exc.characters,
                    "approx_tokens": exc.approx_tokens,
                    "budget_tokens": exc.budget_tokens,
                    "token_count_is_estimate": True,
                },
            ) from None
        await _audit_read(
            rc,
            "conversation.context.viewed",
            str(test_id),
            {
                "run_id": str(test_id),
                "delivery_mode": document["delivery_mode"],
                "kind": kind,
                "format": output,
                "context_hash": document["context_hash"],
            },
        )
        return _ok(_context_body(document, output, document["run"]["snapshot_hash"]))


@router.post(BASE + "/{test_id}/tool-calls")
async def send_test_tool_call(
    request: Request,
    test_id: uuid.UUID,
    body: TestToolCall,
    db: DbDep,
    ctx: AuthzContext = require(ADVANCED),
) -> Any:
    """One tool call exactly as an agent would send it, including deliberately wrong ones. It
    goes through the same dispatcher; there is no bypass."""
    await _visible_run(request, db, ctx, test_id, ADVANCED)
    async with db.unit_of_work() as s:
        rc = _rc(request, ctx, s)
        return _ok(await service.dispatch(rc, test_id, body.model_dump()))

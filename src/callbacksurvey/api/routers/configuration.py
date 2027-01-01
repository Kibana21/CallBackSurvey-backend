"""Configuration authoring and governance API (CP-03B; contract 0.4.0, Milestone 1 operations).

Per-type routes are thin registrations over one lifecycle service, one validation pipeline and
one history/difference service (contracts README "Shared implementation expectation"). Every
operation declares its exact permission; scope is re-checked per object (outside scope: 404).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from callbacksurvey.api.deps import (
    AuthzContext,
    DbDep,
    audit_denial,
    enforce_resource_scope,
    require,
)
from callbacksurvey.api.schemas_cp02 import Market
from callbacksurvey.api.schemas_cp03 import (
    ApproveCommand,
    ArtefactType,
    BundleMember,
    CommentCommand,
    ConfigurationReviewDto,
    ConfigurationReviewPage,
    ConfigurationReviewSummary,
    LifecycleEvent,
    LifecycleEventPage,
    ProgramCreate,
    ProgramDto,
    ProgramPage,
    ProgramVersionDetail,
    ProgramVersionDraftCreate,
    ProgramVersionDraftUpdate,
    RetireCommand,
    ReviewDecision,
    RuleSetVersionDetail,
    RuleSetVersionDraftUpdate,
    SubmitCommand,
    ValidationReport,
    VersionCommand,
    VersionDiff,
    VersionDraftCreate,
    VersionRef,
    VersionState,
    VersionSummary,
    VersionSummaryPage,
)
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.core.pagination import MAX_LIMIT, decode_cursor, encode_cursor
from callbacksurvey.modules.access.policy import decide, granting_scopes
from callbacksurvey.modules.access.scope import ResourceScope
from callbacksurvey.modules.cases import service as cases
from callbacksurvey.modules.configuration import authoring, lifecycle
from callbacksurvey.modules.configuration.lifecycle import (
    MODULE,
    PROFILE,
    PROGRAM,
    RULE_SET,
    STUDIO_TYPES,
    SURVEY,
    Context,
    Located,
)
from callbacksurvey.modules.configuration.models import (
    AssignmentRuleVersion,
    ConfigurationReview,
    Program,
    ProgramVersion,
)
from callbacksurvey.modules.configuration.schema import ordered_schema
from callbacksurvey.modules.sources import service as sources

router = APIRouter()
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
Cursor = Annotated[str | None, Query(max_length=512)]
EDIT = {
    PROGRAM: "program.edit",
    RULE_SET: "assignment.edit",
    MODULE: "survey.edit",
    PROFILE: "profile.edit",
    SURVEY: "survey.edit",
}
READ = {
    PROGRAM: "program.read",
    RULE_SET: "program.read",
    MODULE: "survey.read",
    PROFILE: "survey.read",
    SURVEY: "survey.read",
}
PREFIX = {
    PROGRAM: "/api/v1/program-versions",
    RULE_SET: "/api/v1/rule-set-versions",
    MODULE: "/api/v1/question-module-versions",
    PROFILE: "/api/v1/conversation-profile-versions",
    SURVEY: "/api/v1/survey-versions",
}
NAME = {
    PROGRAM: "ProgramVersion",
    RULE_SET: "RuleSetVersion",
    MODULE: "ModuleVersion",
    PROFILE: "ConversationProfileVersion",
    SURVEY: "SurveyVersion",
}
SUBMISSION = {
    PROGRAM: "ProgramSubmission",
    RULE_SET: "RuleSetSubmission",
    MODULE: "ModuleSubmission",
    PROFILE: "ConversationProfileSubmission",
    SURVEY: "SurveySubmission",
}
# artefact type -> (response model, builder) for the version detail; the survey-side types
# register theirs in `routers/studio.py`.
DETAIL: dict[str, tuple[Any, Callable[[Any, Located], Awaitable[Any]]]] = {}


# --- helpers -------------------------------------------------------------------------------


def _resource(ctx: AuthzContext, program: Program) -> ResourceScope:
    return ResourceScope(
        ctx.org.organisation_code,
        market_code=program.market_code,
        program_code=program.program_code,
        required=("market_code", "program_code"),
    )


def scope_of(ctx: AuthzContext, loc: Located) -> ResourceScope:
    """Programs and survey selection are scoped by market and program; modules, conversation
    styles and surveys by market."""
    if loc.artefact_type in STUDIO_TYPES:
        return ResourceScope(
            ctx.org.organisation_code, market_code=loc.market_code, required=("market_code",)
        )
    return _resource(ctx, loc.program)


def _context(request: Request, ctx: AuthzContext, session: Any) -> Context:
    return Context(
        session=session,
        organisation_id=ctx.org.organisation_id,
        actor=lifecycle.Actor("STAFF", ctx.principal.actor_ref),
        writer=ctx.org.writer,
        now=request.app.state.clock.now(),
        specs_path=request.app.state.settings.callbacksurvey_specs_path,
    )


async def _visible(
    request: Request,
    db: DbDep,
    ctx: AuthzContext,
    artefact_type: str,
    version_id: uuid.UUID,
    permission: str,
) -> Located:
    """Load a version and check the caller's scope for it. Absent and out of scope both: 404."""
    async with db.session() as s:
        loc = await lifecycle.locate(s, ctx.org.organisation_id, artefact_type, version_id)
    if loc is None:
        raise ProblemError(404, "NOT_FOUND")
    await enforce_resource_scope(request, db, ctx, permission, scope_of(ctx, loc))
    return loc


async def _visible_program(
    request: Request, db: DbDep, ctx: AuthzContext, program_id: uuid.UUID, permission: str
) -> Program:
    async with db.session() as s:
        program = await s.get(Program, program_id)
    if program is None or program.organisation_id != ctx.org.organisation_id:
        raise ProblemError(404, "NOT_FOUND")
    await enforce_resource_scope(request, db, ctx, permission, _resource(ctx, program))
    return program


def _ref(v: ProgramVersion | AssignmentRuleVersion | None) -> VersionRef | None:
    return (
        None if v is None else VersionRef(version_id=v.id, version_no=v.version_no, state=v.state)
    )


async def _program_dto(session: Any, program: Program) -> ProgramDto:
    refs = await lifecycle.version_refs(session, program.id)
    return ProgramDto(
        program_id=program.id,
        program_code=program.program_code,
        market_code=program.market_code,
        title=program.title,
        test_only=True,
        active_version=_ref(refs["active_version"]),
        draft_version=_ref(refs["draft_version"]),
        candidate_version=_ref(refs["candidate_version"]),
        created_at=program.created_at,
    )


async def _summary_fields(session: Any, artefact_type: str, v: Any) -> dict[str, Any]:
    review = await lifecycle.latest_review(session, artefact_type, v.id)
    return {
        "version_id": v.id,
        "artefact_type": artefact_type,
        "version_no": v.version_no,
        "state": v.state,
        "test_only": True,
        "row_version": v.row_version,
        # A draft has no frozen content yet: its hash is fixed by Submit (design §2.2 L3).
        "content_hash": None if v.state == "DRAFT" else v.content_hash,
        "based_on_version_id": v.based_on_version_id,
        "change_note": v.change_note,
        "authors": await lifecycle.authors(session, artefact_type, v.id),
        "current_review_id": review.id if review else None,
        "created_at": v.created_at,
        "created_by": v.created_by,
        "updated_at": v.updated_at,
        "updated_by": v.updated_by,
        "frozen_at": v.frozen_at,
        "activated_at": v.activated_at,
        "superseded_at": v.superseded_at,
    }


async def _detail(session: Any, loc: Located) -> Any:
    if loc.artefact_type in DETAIL:
        return await DETAIL[loc.artefact_type][1](session, loc)
    base = await _summary_fields(session, loc.artefact_type, loc.version)
    v = loc.version
    if isinstance(v, ProgramVersion):
        member = await lifecycle.bundled_rule_set(session, loc)
        return ProgramVersionDetail(
            **base,
            program_id=loc.program.id,
            program_code=loc.program.program_code,
            market_code=loc.program.market_code,
            manual_intake_allowed=v.manual_intake_allowed,
            input_schema=ordered_schema(v.input_schema, v.program_document.get("field_order")),
            input_schema_hash=None if v.state == "DRAFT" else v.input_schema_hash,
            classification_map=v.classification_map,
            program_document=v.program_document,
            bundled_rule_set=_ref(member.version if member else None),
        )
    return RuleSetVersionDetail(
        **base,
        program_version_id=v.program_version_id,
        program_code=loc.program.program_code,
        market_code=loc.program.market_code,
        rule_schema_version=v.rule_schema_version,
        rule_document=v.rule_document,
        test_scenarios=v.test_scenarios or [],
        bundled_with_program_version=loc.is_bundled,
    )


async def _reload(db: DbDep, ctx: AuthzContext, loc: Located) -> Any:
    async with db.session() as s:
        fresh = await lifecycle.locate(
            s, ctx.org.organisation_id, loc.artefact_type, loc.version.id
        )
        assert fresh is not None  # noqa: S101 - versions are never deleted
        return await _detail(s, fresh)


# --- programs ------------------------------------------------------------------------------


@router.get("/api/v1/programs", response_model=ProgramPage)
async def list_programs(
    db: DbDep,
    ctx: AuthzContext = require("program.read"),
    cursor: Cursor = None,
    limit: Limit = 25,
    market_code: Market | None = None,
    state: VersionState | None = None,
) -> ProgramPage:
    cur = decode_cursor(cursor, ("c", "m", "f"))
    bound = f"{market_code}|{state}"
    if cur is not None and cur["f"] != bound:
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/query/cursor", "code": "invalid_cursor"}],
        )
    scopes = granting_scopes(ctx.assignments, ctx.grants, "program.read", ctx.org.organisation_code)
    async with db.session() as s:
        rows, more = await authoring.list_programs(
            s,
            ctx.org.organisation_id,
            scopes=scopes,
            market_code=market_code,
            state=state,
            after=(cur["c"], cur["m"]) if cur else None,
            limit=limit,
        )
        items = [await _program_dto(s, p) for p in rows]
    nxt = (
        encode_cursor({"c": rows[-1].program_code, "m": rows[-1].market_code, "f": bound})
        if more and rows
        else None
    )
    return ProgramPage(items=items, next_cursor=nxt)


@router.post("/api/v1/programs", status_code=201, response_model=ProgramDto)
async def create_program(
    request: Request, body: ProgramCreate, db: DbDep, ctx: AuthzContext = require("program.edit")
) -> ProgramDto:
    resource = ResourceScope(
        ctx.org.organisation_code,
        market_code=body.market_code,
        program_code=body.program_code,
        required=("market_code", "program_code"),
    )
    await enforce_resource_scope(request, db, ctx, "program.edit", resource)
    async with db.unit_of_work() as s:
        program = await lifecycle.create_program(
            _context(request, ctx, s), body.program_code, body.market_code, body.title
        )
    async with db.session() as s:
        return await _program_dto(s, program)


@router.get("/api/v1/programs/{program_id}", response_model=ProgramDto)
async def get_program(
    request: Request, program_id: uuid.UUID, db: DbDep, ctx: AuthzContext = require("program.read")
) -> ProgramDto:
    program = await _visible_program(request, db, ctx, program_id, "program.read")
    async with db.session() as s:
        return await _program_dto(s, program)


async def _version_page(
    db: DbDep,
    artefact_type: str,
    parent_id: uuid.UUID,
    state: str | None,
    cursor: str | None,
    limit: int,
) -> VersionSummaryPage:
    cur = decode_cursor(cursor, ("n",))
    async with db.session() as s:
        rows, more = await authoring.list_versions(
            s,
            artefact_type,
            parent_id,
            state=state,
            before_version_no=int(cur["n"]) if cur else None,
            limit=limit,
        )
        items = [VersionSummary(**await _summary_fields(s, artefact_type, v)) for v in rows]
    nxt = encode_cursor({"n": rows[-1].version_no}) if more and rows else None
    return VersionSummaryPage(items=items, next_cursor=nxt)


@router.get("/api/v1/programs/{program_id}/versions", response_model=VersionSummaryPage)
async def list_program_versions(
    request: Request,
    program_id: uuid.UUID,
    db: DbDep,
    ctx: AuthzContext = require("program.read"),
    cursor: Cursor = None,
    limit: Limit = 25,
    state: VersionState | None = None,
) -> VersionSummaryPage:
    await _visible_program(request, db, ctx, program_id, "program.read")
    return await _version_page(db, PROGRAM, program_id, state, cursor, limit)


@router.post(
    "/api/v1/programs/{program_id}/versions", status_code=201, response_model=ProgramVersionDetail
)
async def create_program_version_draft(
    request: Request,
    program_id: uuid.UUID,
    body: ProgramVersionDraftCreate,
    db: DbDep,
    ctx: AuthzContext = require("program.edit"),
) -> Any:
    await _visible_program(request, db, ctx, program_id, "program.edit")
    source = None
    if body.based_on_version_id is not None:
        # Any program version in the caller's scope may be copied; otherwise it does not exist.
        source = await _based_on(request, db, ctx, PROGRAM, body.based_on_version_id)
    async with db.unit_of_work() as s:
        loc = await lifecycle.create_program_draft(
            _context(request, ctx, s), program_id, source, body.carry_forward_rules
        )
    return await _reload(db, ctx, loc)


async def _based_on(
    request: Request, db: DbDep, ctx: AuthzContext, artefact_type: str, version_id: uuid.UUID
) -> Located:
    async with db.session() as s:
        loc = await lifecycle.locate(s, ctx.org.organisation_id, artefact_type, version_id)
    decision = (
        decide(
            ctx.assignments,
            ctx.grants,
            READ[artefact_type],
            ctx.org.organisation_code,
            scope_of(ctx, loc),
        )
        if loc is not None
        else None
    )
    if loc is None or decision is None or not decision.allowed:
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/based_on_version_id", "code": "unknown_version"}],
        )
    return loc


@router.put("/api/v1/program-versions/{version_id}", response_model=ProgramVersionDetail)
async def update_program_version_draft(
    request: Request,
    version_id: uuid.UUID,
    body: ProgramVersionDraftUpdate,
    db: DbDep,
    ctx: AuthzContext = require("program.edit"),
) -> Any:
    await _visible(request, db, ctx, PROGRAM, version_id, "program.edit")
    async with db.unit_of_work() as s:
        loc = await lifecycle.save_program_draft(
            _context(request, ctx, s),
            version_id,
            body.expected_row_version,
            input_schema=body.input_schema,
            program_document=body.program_document,
            manual_intake_allowed=body.manual_intake_allowed,
        )
    return await _reload(db, ctx, loc)


# --- rule sets -----------------------------------------------------------------------------


@router.get("/api/v1/program-versions/{version_id}/rule-sets", response_model=VersionSummaryPage)
async def list_rule_set_versions(
    request: Request,
    version_id: uuid.UUID,
    db: DbDep,
    ctx: AuthzContext = require("program.read"),
    cursor: Cursor = None,
    limit: Limit = 25,
    state: VersionState | None = None,
) -> VersionSummaryPage:
    await _visible(request, db, ctx, PROGRAM, version_id, "program.read")
    return await _version_page(db, RULE_SET, version_id, state, cursor, limit)


@router.post(
    "/api/v1/program-versions/{version_id}/rule-sets",
    status_code=201,
    response_model=RuleSetVersionDetail,
)
async def create_rule_set_version_draft(
    request: Request,
    version_id: uuid.UUID,
    body: VersionDraftCreate,
    db: DbDep,
    ctx: AuthzContext = require("assignment.edit"),
) -> Any:
    await _visible(request, db, ctx, PROGRAM, version_id, "assignment.edit")
    source = None
    if body.based_on_version_id is not None:
        source = await _based_on(request, db, ctx, RULE_SET, body.based_on_version_id)
    async with db.unit_of_work() as s:
        loc = await lifecycle.create_rule_set_draft(_context(request, ctx, s), version_id, source)
    return await _reload(db, ctx, loc)


@router.put("/api/v1/rule-set-versions/{version_id}", response_model=RuleSetVersionDetail)
async def update_rule_set_version_draft(
    request: Request,
    version_id: uuid.UUID,
    body: RuleSetVersionDraftUpdate,
    db: DbDep,
    ctx: AuthzContext = require("assignment.edit"),
) -> Any:
    await _visible(request, db, ctx, RULE_SET, version_id, "assignment.edit")
    async with db.unit_of_work() as s:
        loc = await lifecycle.save_rule_set_draft(
            _context(request, ctx, s),
            version_id,
            body.expected_row_version,
            body.rule_document,
            body.test_scenarios,
        )
    return await _reload(db, ctx, loc)


# --- operations shared by every artefact type ----------------------------------------------


def register(artefact_type: str) -> None:
    """Routes every artefact type has: the lifecycle commands, read, validate, history and
    differences. One registration per type; no per-type lifecycle code."""
    prefix, name, edit = PREFIX[artefact_type], NAME[artefact_type], EDIT[artefact_type]
    read = READ[artefact_type]
    model: Any = (
        DETAIL[artefact_type][0]
        if artefact_type in DETAIL
        else ProgramVersionDetail
        if artefact_type == PROGRAM
        else RuleSetVersionDetail
    )

    def command(
        path: str,
        operation: str,
        permission: str,
        body_type: Any,
        run: Callable[[Context, uuid.UUID, Any, Located], Awaitable[Located]],
    ) -> None:
        async def endpoint(
            request: Request,
            version_id: uuid.UUID,
            body: Any,
            db: DbDep,
            ctx: AuthzContext = require(permission),
        ) -> Any:
            seen = await _visible(request, db, ctx, artefact_type, version_id, permission)
            try:
                async with db.unit_of_work() as s:
                    loc = await run(_context(request, ctx, s), version_id, body, seen)
            except ProblemError as exc:
                if exc.code == "SOD_CONFLICT":
                    await audit_denial(request, db, ctx, permission, "sod_conflict")
                raise
            return await _reload(db, ctx, loc)

        endpoint.__name__ = operation
        endpoint.__annotations__["body"] = body_type  # resolved per registration
        router.add_api_route(
            f"{prefix}/{{version_id}}/{path}", endpoint, methods=["POST"], response_model=model
        )

    async def submit(c: Context, vid: uuid.UUID, b: SubmitCommand, _: Located) -> Located:
        acknowledged = frozenset((w.code, w.pointer) for w in b.acknowledged_warnings)
        return await lifecycle.submit(
            c, artefact_type, vid, b.expected_row_version, b.change_note, acknowledged
        )

    async def cancel(c: Context, vid: uuid.UUID, b: CommentCommand, _: Located) -> Located:
        return await lifecycle.cancel_submission(
            c, artefact_type, vid, b.expected_row_version, b.comment
        )

    async def discard(c: Context, vid: uuid.UUID, b: VersionCommand, _: Located) -> Located:
        return await lifecycle.discard(c, artefact_type, vid, b.expected_row_version)

    async def approve(c: Context, vid: uuid.UUID, b: ApproveCommand, _: Located) -> Located:
        return await lifecycle.approve(
            c, artefact_type, vid, b.expected_row_version, b.expected_content_hash, b.comment
        )

    async def reject(c: Context, vid: uuid.UUID, b: CommentCommand, _: Located) -> Located:
        return await lifecycle.reject(c, artefact_type, vid, b.expected_row_version, b.comment)

    async def publish(c: Context, vid: uuid.UUID, b: VersionCommand, _: Located) -> Located:
        return await lifecycle.publish(c, artefact_type, vid, b.expected_row_version)

    async def retire(c: Context, vid: uuid.UUID, b: RetireCommand, seen: Located) -> Located:
        if artefact_type in STUDIO_TYPES:
            return await lifecycle.retire(
                c,
                artefact_type,
                vid,
                b.expected_row_version,
                b.reason_code,
                lifecycle.RetireFacts(),
            )
        # Facts owned by other modules, read through their services (AGENTS.md §4).
        facts = lifecycle.RetireFacts(
            source_granted=await sources.program_is_granted(
                c.session, c.organisation_id, seen.program.program_code, seen.program.market_code
            ),
            unresolved_cases=await cases.has_unresolved_cases(c.session, seen.program_version.id),
        )
        return await lifecycle.retire(
            c, artefact_type, vid, b.expected_row_version, b.reason_code, facts
        )

    command("submit", f"submit{name}", edit, SubmitCommand, submit)
    command("cancel-submission", f"cancel{SUBMISSION[artefact_type]}", edit, CommentCommand, cancel)
    command("discard", f"discard{name}", edit, VersionCommand, discard)
    command("approve", f"approve{name}", "survey.approve", ApproveCommand, approve)
    command("reject", f"reject{name}", "survey.approve", CommentCommand, reject)
    command("publish", f"publish{name}", "survey.activate", VersionCommand, publish)
    command("retire", f"retire{name}", "survey.activate", RetireCommand, retire)

    async def get_version(
        request: Request,
        version_id: uuid.UUID,
        db: DbDep,
        ctx: AuthzContext = require(read),
    ) -> Any:
        loc = await _visible(request, db, ctx, artefact_type, version_id, read)
        return await _reload(db, ctx, loc)

    async def validate(
        request: Request,
        version_id: uuid.UUID,
        db: DbDep,
        ctx: AuthzContext = require(read),
    ) -> Any:
        await _visible(request, db, ctx, artefact_type, version_id, read)
        async with db.session() as s:
            loc = await lifecycle.locate(s, ctx.org.organisation_id, artefact_type, version_id)
            assert loc is not None  # noqa: S101
            return await lifecycle.validate(_context(request, ctx, s), loc)

    async def lifecycle_events(
        request: Request,
        version_id: uuid.UUID,
        db: DbDep,
        ctx: AuthzContext = require(read),
        cursor: Cursor = None,
        limit: Limit = 25,
    ) -> LifecycleEventPage:
        await _visible(request, db, ctx, artefact_type, version_id, read)
        cur = decode_cursor(cursor, ("s",))
        async with db.session() as s:
            rows, more = await authoring.list_events(
                s, version_id, after_seq=int(cur["s"]) if cur else None, limit=limit
            )
        items = [
            LifecycleEvent(
                event_id=e.id,
                artefact_type=e.artefact_type,
                version_id=e.version_id,
                command=e.command,
                from_state=e.from_state,
                to_state=e.to_state,
                version_no=e.version_no,
                actor_ref=e.actor_ref,
                occurred_at=e.occurred_at,
                comment=e.comment,
                reason_code=e.reason_code,
                content_hash=e.content_hash,
                correlation_id=e.correlation_id,
            )
            for e in rows
        ]
        nxt = encode_cursor({"s": rows[-1].seq}) if more and rows else None
        return LifecycleEventPage(items=items, next_cursor=nxt)

    async def version_diff(
        request: Request,
        version_id: uuid.UUID,
        db: DbDep,
        ctx: AuthzContext = require(read),
        against: uuid.UUID | None = None,
    ) -> Any:
        loc = await _visible(request, db, ctx, artefact_type, version_id, read)
        async with db.session() as s:
            if against is None:
                other = await lifecycle.default_diff_target(s, loc)
            else:
                other = await lifecycle.locate(s, ctx.org.organisation_id, artefact_type, against)
                # Rule sets of one program are comparable across its versions (carry forward).
                same = other is not None and other.artefact.id == loc.artefact.id
                if not same:
                    raise ProblemError(
                        422,
                        "VALIDATION_FAILED",
                        errors=[{"pointer": "/query/against", "code": "different_artefact"}],
                    )
            return await lifecycle.diff(s, loc, other)

    for path, fn, method, response, op in (
        ("", get_version, "GET", model, f"get{name}"),
        ("/validate", validate, "POST", ValidationReport, f"validate{name}"),
        (
            "/lifecycle-events",
            lifecycle_events,
            "GET",
            LifecycleEventPage,
            f"list{name}LifecycleEvents",
        ),
        ("/diff", version_diff, "GET", VersionDiff, f"get{name}Diff"),
    ):
        fn.__name__ = op
        router.add_api_route(
            f"{prefix}/{{version_id}}{path}", fn, methods=[method], response_model=response
        )


register(PROGRAM)
register(RULE_SET)


# --- reviews (approvals) -------------------------------------------------------------------


def _allowed(ctx: AuthzContext, permission: str, loc: Located) -> bool:
    return decide(
        ctx.assignments,
        ctx.grants,
        permission,
        ctx.org.organisation_code,
        scope_of(ctx, loc),
    ).allowed


async def _review_summary(
    session: Any, ctx: AuthzContext, review: ConfigurationReview, loc: Located
) -> dict[str, Any]:
    can_decide = review.decision is None and _allowed(ctx, "survey.approve", loc)
    if can_decide:
        members = await lifecycle.bundle_of(
            Context(
                session,
                ctx.org.organisation_id,
                lifecycle.Actor("STAFF", ""),
                ctx.org.writer,
                datetime.min,
                "",
            ),
            loc,
        )
        for m in members:
            if ctx.principal.actor_ref in await lifecycle.authors(
                session, m.artefact_type, m.version.id
            ):
                can_decide = False
    return {
        "review_id": review.id,
        "artefact_type": review.artefact_type,
        "code": loc.code,
        "market_code": loc.market_code,
        "title": loc.title,
        "version_id": loc.version.id,
        "version_no": loc.version.version_no,
        "state": loc.version.state,
        "content_hash": review.content_hash,
        "change_note": review.change_note,
        "submitted_by": review.submitted_by,
        "submitted_at": review.submitted_at,
        "decision": review.decision or "PENDING",
        "decided_by": review.decided_by,
        "decided_at": review.decided_at,
        "decision_comment": review.decision_comment,
        "can_decide": can_decide,
    }


def _public_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """The contract's ReleaseEvidence. `test_only` is part of it: every CP-03 approval is an
    approval of synthetic configuration on static evidence (configuration-authoring.md §7.5)."""
    return {**evidence, "test_only": bool(evidence.get("test_only", True))}


@router.get("/api/v1/configuration-reviews", response_model=ConfigurationReviewPage)
async def list_configuration_reviews(
    db: DbDep,
    ctx: AuthzContext = require("survey.read"),
    cursor: Cursor = None,
    limit: Limit = 25,
    artefact_type: ArtefactType | None = None,
    decision: ReviewDecision | None = None,
    market_code: Market | None = None,
) -> ConfigurationReviewPage:
    cur = decode_cursor(cursor, ("t", "i"))
    before = (datetime.fromisoformat(cur["t"]), uuid.UUID(cur["i"])) if cur else None

    def visible(loc: Located) -> bool:
        # Program and rule-set reviews need program.read in scope as well; otherwise omitted.
        return _allowed(ctx, "survey.read", loc) and (
            loc.artefact_type in STUDIO_TYPES or _allowed(ctx, "program.read", loc)
        )

    async with db.session() as s:
        rows, more = await authoring.list_reviews(
            s,
            ctx.org.organisation_id,
            visible=visible,
            artefact_type=artefact_type,
            decision=decision,
            market_code=market_code,
            before=before,
            limit=limit,
        )
        items = [
            ConfigurationReviewSummary(**await _review_summary(s, ctx, r, loc)) for r, loc in rows
        ]
    nxt = (
        encode_cursor({"t": rows[-1][0].submitted_at.isoformat(), "i": str(rows[-1][0].id)})
        if more and rows
        else None
    )
    return ConfigurationReviewPage(items=items, next_cursor=nxt)


@router.get("/api/v1/configuration-reviews/{review_id}", response_model=ConfigurationReviewDto)
async def get_configuration_review(
    request: Request, review_id: uuid.UUID, db: DbDep, ctx: AuthzContext = require("survey.read")
) -> ConfigurationReviewDto:
    async with db.session() as s:
        review = await s.get(ConfigurationReview, review_id)
        loc = (
            await lifecycle.locate(
                s, ctx.org.organisation_id, review.artefact_type, review.version_id
            )
            if review is not None and review.organisation_id == ctx.org.organisation_id
            else None
        )
    if review is None or loc is None:
        raise ProblemError(404, "NOT_FOUND")
    needed = (
        ("survey.read",) if loc.artefact_type in STUDIO_TYPES else ("survey.read", "program.read")
    )
    for permission in needed:
        await enforce_resource_scope(request, db, ctx, permission, scope_of(ctx, loc))
    async with db.session() as s:
        members = await authoring.bundle_members(s, ctx.org.organisation_id, review)
        summary = await _review_summary(s, ctx, review, loc)
    return ConfigurationReviewDto(
        **summary,
        bundle=[
            BundleMember(
                artefact_type=m.artefact_type,
                code=m.code,
                version_id=m.version.id,
                version_no=m.version.version_no,
                state=m.version.state,
                content_hash=r.content_hash,
            )
            for r, m in members
        ],
        evidence=_public_evidence(review.evidence),
        bundle_evidence=[_public_evidence(r.evidence) for r, _m in members if r.id != review.id],
    )

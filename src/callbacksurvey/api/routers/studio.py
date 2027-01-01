"""Library modules, conversation styles and surveys (CP-03D/E; contract 0.4.0).

Thin registrations: identity, draft save, where-used, routing picture and preview are specific
to these types; every lifecycle command, validation, history and difference route is the shared
registration of `routers/configuration.py`. Scope is by market (outside scope: 404).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Path, Request

from callbacksurvey.api.deps import AuthzContext, DbDep, enforce_resource_scope, require
from callbacksurvey.api.routers import configuration as shared
from callbacksurvey.api.routers.configuration import Cursor, Limit
from callbacksurvey.api.schemas_cp02 import Market
from callbacksurvey.api.schemas_cp03 import (
    ConversationProfileCreate,
    ConversationProfileDto,
    ConversationProfilePage,
    ConversationProfileVersionDetail,
    ConversationProfileVersionDraftUpdate,
    ModuleCreate,
    ModuleDto,
    ModuleKind,
    ModulePage,
    ModuleVersionDetail,
    ModuleVersionDraftUpdate,
    SurveyCreate,
    SurveyDto,
    SurveyGraph,
    SurveyPage,
    SurveyPreview,
    SurveyPreviewRequest,
    SurveyUsagePage,
    SurveyVersionDetail,
    SurveyVersionDraftUpdate,
    VersionDraftCreate,
    VersionState,
    VersionSummaryPage,
)
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.core.pagination import decode_cursor, encode_cursor
from callbacksurvey.modules.access.policy import granting_scopes
from callbacksurvey.modules.access.scope import ResourceScope
from callbacksurvey.modules.configuration import lifecycle
from callbacksurvey.modules.configuration.lifecycle import MODULE, PROFILE, SURVEY, TABLES, Located
from callbacksurvey.modules.configuration.schema import validate_variables
from callbacksurvey.modules.surveys import service as studio

router = APIRouter()
ARTEFACTS = {
    MODULE: ("/api/v1/question-modules", "module_id", "Module", "Modules"),
    PROFILE: (
        "/api/v1/conversation-profiles",
        "profile_id",
        "ConversationProfile",
        "ConversationProfiles",
    ),
    SURVEY: ("/api/v1/surveys", "survey_id", "Survey", "Surveys"),
}
DTO: dict[str, tuple[Any, Any, Any]] = {
    MODULE: (ModuleDto, ModulePage, ModuleCreate),
    PROFILE: (ConversationProfileDto, ConversationProfilePage, ConversationProfileCreate),
    SURVEY: (SurveyDto, SurveyPage, SurveyCreate),
}


def _contract(entries: Any) -> list[dict[str, Any]]:
    """The contract's `InputContractEntry` (the stored document calls the list `enum_values`)."""
    return [
        {
            "fact": e["fact"],
            "type": "array" if e["type"] == "object_array" else e["type"],
            "enum": list(e.get("enum_values", [])),
            "needs_value": bool(e["needs_value"]),
        }
        for e in (entries or [])
    ]


async def _module_detail(session: Any, loc: Located) -> ModuleVersionDetail:
    v = loc.version
    return ModuleVersionDetail(
        **await shared._summary_fields(session, MODULE, v),
        module_id=loc.artefact.id,
        module_code=loc.code,
        market_code=loc.market_code,
        kind=v.kind,
        definition_document=v.definition_document,
        input_contract=_contract(v.input_contract),
        reference_program_version_id=v.reference_program_version_id,
    )


async def _profile_detail(session: Any, loc: Located) -> ConversationProfileVersionDetail:
    v = loc.version
    return ConversationProfileVersionDetail(
        **await shared._summary_fields(session, PROFILE, v),
        profile_id=loc.artefact.id,
        profile_code=loc.code,
        market_code=loc.market_code,
        definition_document=v.definition_document,
    )


async def _hold(session: Any, version_id: uuid.UUID) -> dict[str, Any] | None:
    hold = await lifecycle.open_hold(session, version_id)
    if hold is None:
        return None
    return {
        "hold_id": hold.id,
        "reason_code": hold.reason_code,
        "comment": hold.comment,
        "placed_by": hold.placed_by,
        "placed_at": hold.placed_at,
    }


async def _survey_detail(session: Any, loc: Located) -> SurveyVersionDetail:
    v = loc.version
    document = v.definition_document or {}
    frozen = v.state != "DRAFT"
    resolved = await studio.resolve(
        session, loc.organisation_id, loc.market_code, document, frozen=frozen
    )
    dependencies = resolved.dependencies
    if frozen:
        review = await lifecycle.latest_review(session, SURVEY, v.id)
        dependencies = (review.evidence or {}).get("dependencies", []) if review else []
    return SurveyVersionDetail(
        **await shared._summary_fields(session, SURVEY, v),
        availability=await lifecycle.availability(session, v),
        hold=await _hold(session, v.id),
        survey_id=loc.artefact.id,
        survey_code=loc.code,
        market_code=loc.market_code,
        title=v.title,
        document_form="RESOLVED" if frozen and v.definition_hash else "AUTHORING",
        definition_document=document,
        definition_hash=v.definition_hash if frozen else None,
        executable=v.state == "ACTIVE" and v.definition_hash is not None,
        input_contract=_contract(v.input_contract),
        dependencies=dependencies,
        reference_program_version_id=v.reference_program_version_id,
    )


shared.DETAIL[MODULE] = (ModuleVersionDetail, _module_detail)
shared.DETAIL[PROFILE] = (ConversationProfileVersionDetail, _profile_detail)
shared.DETAIL[SURVEY] = (SurveyVersionDetail, _survey_detail)


def _market(ctx: AuthzContext, market_code: str) -> ResourceScope:
    return ResourceScope(
        ctx.org.organisation_code, market_code=market_code, required=("market_code",)
    )


async def _artefact_dto(session: Any, artefact_type: str, row: Any) -> Any:
    refs = await lifecycle.version_refs(session, row.id, artefact_type)
    code_attr, id_name = TABLES[artefact_type][3], ARTEFACTS[artefact_type][1]
    values: dict[str, Any] = {
        id_name: row.id,
        code_attr: getattr(row, code_attr),
        "market_code": row.market_code,
        "title": row.title,
        "test_only": True,
        "active_version": shared._ref(refs["active_version"]),
        "draft_version": shared._ref(refs["draft_version"]),
        "candidate_version": shared._ref(refs["candidate_version"]),
        "created_at": row.created_at,
    }
    if artefact_type == MODULE:
        values["kind"] = await studio.module_kind(session, row.id)
    return DTO[artefact_type][0](**values)


async def _visible_artefact(
    request: Request,
    db: DbDep,
    ctx: AuthzContext,
    artefact_type: str,
    artefact_id: uuid.UUID,
    permission: str,
) -> Any:
    parent = TABLES[artefact_type][2]
    async with db.session() as s:
        row = await s.get(parent, artefact_id)
    if row is None or row.organisation_id != ctx.org.organisation_id:
        raise ProblemError(404, "NOT_FOUND")
    await enforce_resource_scope(request, db, ctx, permission, _market(ctx, row.market_code))
    return row


def _register_artefact(artefact_type: str) -> None:
    base, id_name, name, plural = ARTEFACTS[artefact_type]
    dto, page, create_model = DTO[artefact_type]
    edit, read = shared.EDIT[artefact_type], shared.READ[artefact_type]
    code_attr = TABLES[artefact_type][3]

    async def list_all(
        db: DbDep,
        ctx: AuthzContext = require(read),
        cursor: Cursor = None,
        limit: Limit = 25,
        market_code: Market | None = None,
        state: VersionState | None = None,
        kind: ModuleKind | None = None,
        include_unused: bool = False,
    ) -> Any:
        cur = decode_cursor(cursor, ("c", "m", "f"))
        bound = f"{market_code}|{state}|{kind}|{include_unused}"
        if cur is not None and cur["f"] != bound:
            raise ProblemError(
                422,
                "VALIDATION_FAILED",
                errors=[{"pointer": "/query/cursor", "code": "invalid_cursor"}],
            )
        scopes = granting_scopes(ctx.assignments, ctx.grants, read, ctx.org.organisation_code)
        async with db.session() as s:
            rows, more = await studio.list_artefacts(
                s,
                ctx.org.organisation_id,
                artefact_type,
                scopes=scopes,
                market_code=market_code,
                state=state,
                kind=kind,
                after=(cur["c"], cur["m"]) if cur else None,
                limit=limit,
                include_unused=include_unused,
            )
            items = [await _artefact_dto(s, artefact_type, r) for r in rows]
        nxt = (
            encode_cursor(
                {"c": getattr(rows[-1], code_attr), "m": rows[-1].market_code, "f": bound}
            )
            if more and rows
            else None
        )
        return page(items=items, next_cursor=nxt)

    async def create(
        request: Request, body: Any, db: DbDep, ctx: AuthzContext = require(edit)
    ) -> Any:
        await enforce_resource_scope(request, db, ctx, edit, _market(ctx, body.market_code))
        async with db.unit_of_work() as s:
            row = await studio.create_artefact(
                shared._context(request, ctx, s),
                artefact_type,
                getattr(body, code_attr),
                body.market_code,
                body.title,
                getattr(body, "kind", None),
            )
        async with db.session() as s:
            return await _artefact_dto(s, artefact_type, row)

    create.__annotations__["body"] = create_model

    async def get_one(
        request: Request, artefact_id: uuid.UUID, db: DbDep, ctx: AuthzContext = require(read)
    ) -> Any:
        row = await _visible_artefact(request, db, ctx, artefact_type, artefact_id, read)
        async with db.session() as s:
            return await _artefact_dto(s, artefact_type, row)

    async def list_versions(
        request: Request,
        artefact_id: uuid.UUID,
        db: DbDep,
        ctx: AuthzContext = require(read),
        cursor: Cursor = None,
        limit: Limit = 25,
        state: VersionState | None = None,
    ) -> VersionSummaryPage:
        await _visible_artefact(request, db, ctx, artefact_type, artefact_id, read)
        return await shared._version_page(db, artefact_type, artefact_id, state, cursor, limit)

    async def create_draft(
        request: Request,
        artefact_id: uuid.UUID,
        body: VersionDraftCreate,
        db: DbDep,
        ctx: AuthzContext = require(edit),
    ) -> Any:
        await _visible_artefact(request, db, ctx, artefact_type, artefact_id, edit)
        source = None
        if body.based_on_version_id is not None:
            source = await shared._based_on(
                request, db, ctx, artefact_type, body.based_on_version_id
            )
        async with db.unit_of_work() as s:
            loc = await studio.create_draft(
                shared._context(request, ctx, s),
                artefact_type,
                artefact_id,
                source,
            )
        return await shared._reload(db, ctx, loc)

    # The contract names the path parameter per type (module_id, profile_id, survey_id).
    by_id: tuple[Any, ...] = (get_one, list_versions, create_draft)
    for handler in by_id:
        handler.__annotations__["artefact_id"] = Annotated[uuid.UUID, Path(alias=id_name)]
    detail = shared.DETAIL[artefact_type][0]
    if artefact_type != MODULE:
        # Only modules are filtered by kind; the other lists do not take the parameter.
        async def list_plain(
            db: DbDep,
            ctx: AuthzContext = require(read),
            cursor: Cursor = None,
            limit: Limit = 25,
            market_code: Market | None = None,
            state: VersionState | None = None,
            include_unused: bool = False,
        ) -> Any:
            return await list_all(db, ctx, cursor, limit, market_code, state, None, include_unused)

        lister: Any = list_plain
    else:
        lister = list_all
    for path, fn, method, response, op, status in (
        ("", lister, "GET", page, f"list{plural}", 200),
        ("", create, "POST", dto, f"create{name}", 201),
        (f"/{{{id_name}}}", get_one, "GET", dto, f"get{name}", 200),
        (
            f"/{{{id_name}}}/versions",
            list_versions,
            "GET",
            VersionSummaryPage,
            f"list{name}Versions",
            200,
        ),
        (
            f"/{{{id_name}}}/versions",
            create_draft,
            "POST",
            detail,
            f"create{name}VersionDraft",
            201,
        ),
    ):
        fn.__name__ = op
        router.add_api_route(
            f"{base}{path}", fn, methods=[method], response_model=response, status_code=status
        )


def _register_save(artefact_type: str, body_model: Any) -> None:
    edit = shared.EDIT[artefact_type]

    async def save(
        request: Request,
        version_id: uuid.UUID,
        body: Any,
        db: DbDep,
        ctx: AuthzContext = require(edit),
    ) -> Any:
        await shared._visible(request, db, ctx, artefact_type, version_id, edit)
        reference = getattr(body, "reference_program_version_id", None)
        if reference is not None:
            # The reference program must be one the author may read; otherwise it does not exist.
            await shared._based_on(request, db, ctx, lifecycle.PROGRAM, reference)
        async with db.unit_of_work() as s:
            loc = await studio.save_draft(
                shared._context(request, ctx, s),
                artefact_type,
                version_id,
                body.expected_row_version,
                body.definition_document,
                title=getattr(body, "title", None),
                reference_program_version_id=reference,
            )
        return await shared._reload(db, ctx, loc)

    save.__annotations__["body"] = body_model
    save.__name__ = f"update{shared.NAME[artefact_type]}Draft"
    router.add_api_route(
        f"{shared.PREFIX[artefact_type]}/{{version_id}}",
        save,
        methods=["PUT"],
        response_model=shared.DETAIL[artefact_type][0],
    )


def _register_usage(artefact_type: str, name: str) -> None:
    async def usage(
        request: Request,
        version_id: uuid.UUID,
        db: DbDep,
        ctx: AuthzContext = require("survey.read"),
        cursor: Cursor = None,
        limit: Limit = 25,
    ) -> SurveyUsagePage:
        loc = await shared._visible(request, db, ctx, artefact_type, version_id, "survey.read")
        cur = decode_cursor(cursor, ("c", "n", "p"))
        scopes = granting_scopes(
            ctx.assignments, ctx.grants, "survey.read", ctx.org.organisation_code
        )
        async with db.session() as s:
            items, more = await studio.usage(
                s,
                loc,
                scopes=scopes,
                after=(cur["c"], int(cur["n"]), int(cur["p"])) if cur else None,
                limit=limit,
            )
        nxt = (
            encode_cursor(
                {
                    "c": items[-1]["survey_code"],
                    "n": items[-1]["version_no"],
                    "p": items[-1]["position"] or 0,
                }
            )
            if more and items
            else None
        )
        return SurveyUsagePage(items=items, next_cursor=nxt)

    usage.__name__ = name
    router.add_api_route(
        f"{shared.PREFIX[artefact_type]}/{{version_id}}/usage",
        usage,
        methods=["GET"],
        response_model=SurveyUsagePage,
    )


for _type in (MODULE, PROFILE, SURVEY):
    _register_artefact(_type)
_register_save(MODULE, ModuleVersionDraftUpdate)
_register_save(PROFILE, ConversationProfileVersionDraftUpdate)
_register_save(SURVEY, SurveyVersionDraftUpdate)
_register_usage(MODULE, "listModuleUsage")
_register_usage(PROFILE, "listConversationProfileUsage")
for _type in (MODULE, PROFILE, SURVEY):
    shared.register(_type)


def _compilable(loc: Located) -> None:
    document = loc.version.definition_document
    if not isinstance(document, dict) or not isinstance(document.get("sections"), list):
        raise lifecycle.conflict("VALIDATION_BLOCKED")


@router.get("/api/v1/survey-versions/{version_id}/graph", response_model=SurveyGraph)
async def get_survey_graph(
    request: Request, version_id: uuid.UUID, db: DbDep, ctx: AuthzContext = require("survey.read")
) -> Any:
    await shared._visible(request, db, ctx, SURVEY, version_id, "survey.read")
    async with db.session() as s:
        loc = await lifecycle.locate(s, ctx.org.organisation_id, SURVEY, version_id)
        assert loc is not None  # noqa: S101 - just checked
        _compilable(loc)
        return await studio.survey_graph(shared._context(request, ctx, s), loc)


@router.post("/api/v1/survey-versions/{version_id}/preview", response_model=SurveyPreview)
async def preview_survey(
    request: Request,
    version_id: uuid.UUID,
    body: SurveyPreviewRequest,
    db: DbDep,
    ctx: AuthzContext = require("survey.read"),
) -> Any:
    """No model call, nothing stored, not audited; the body is never logged (§5.6)."""
    await shared._visible(request, db, ctx, SURVEY, version_id, "survey.read")
    async with db.session() as s:
        program = await studio.reference_program(
            s, ctx.org.organisation_id, body.program_version_id
        )
        if program is None:
            raise ProblemError(
                422,
                "VALIDATION_FAILED",
                errors=[{"pointer": "/program_version_id", "code": "unknown_version"}],
            )
        errors = validate_variables(
            program.input_schema, body.sample_variables, "/sample_variables"
        )
        if errors:
            raise ProblemError(422, "VALIDATION_FAILED", errors=errors)
        loc = await lifecycle.locate(s, ctx.org.organisation_id, SURVEY, version_id)
        assert loc is not None  # noqa: S101 - just checked
        _compilable(loc)
        return await studio.survey_preview(
            shared._context(request, ctx, s),
            loc,
            program,
            language=body.language,
            variables=body.sample_variables,
            sample_answers=body.sample_answers,
            identity_gate=body.identity_gate,
            identity_failed_attempts=body.identity_failed_attempts,
            customer_event=body.customer_event,
            customer_event_at=body.customer_event_at,
        )

"""Source registry administration (AC-F002-017; access-control-model.md §8)."""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request

from callbacksurvey.api.deps import AuthzContext, DbDep, enforce_resource_scope, require
from callbacksurvey.api.schemas_cp02 import (
    IdentityBindingDto,
    ProgramGrantDto,
    SourceCreate,
    SourceDto,
    SourcePage,
    SourceProgramGrantsCommand,
    SourceStatusCommand,
)
from callbacksurvey.core.config import Settings
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.core.pagination import MAX_LIMIT, decode_cursor, encode_cursor
from callbacksurvey.modules.access.policy import granting_scopes
from callbacksurvey.modules.access.scope import ResourceScope
from callbacksurvey.modules.configuration import service as configuration
from callbacksurvey.modules.sources import service as sources
from callbacksurvey.modules.sources.service import Actor, RegisterCommand, SourceRecord

router = APIRouter()
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]


def source_dto(r: SourceRecord) -> SourceDto:
    binding = (
        IdentityBindingDto(issuer=r.identity_issuer, client_id=r.identity_client_id)
        if r.identity_issuer and r.identity_client_id
        else None
    )
    return SourceDto(
        source_id=r.id,
        source_code=r.source_code,
        source_type=r.source_type,
        is_synthetic=r.is_synthetic,
        active=r.active,
        identity_binding=binding,
        program_grants=[ProgramGrantDto(program_code=p, market_code=m) for p, m in r.grants],
        row_version=r.row_version,
        created_at=r.created_at,
        updated_at=r.updated_at,
    )


def _actor(ctx: AuthzContext) -> Actor:
    return Actor("STAFF", ctx.principal.actor_ref)


def _resource(ctx: AuthzContext, r: SourceRecord) -> ResourceScope:
    return ResourceScope(
        ctx.org.organisation_code, source_code=r.source_code, required=("source_code",)
    )


@router.get("/api/v1/sources", response_model=SourcePage)
async def list_sources(
    db: DbDep,
    ctx: AuthzContext = require("source.read"),
    cursor: Annotated[str | None, Query(max_length=512)] = None,
    limit: Limit = 25,
    active: bool | None = None,
    source_type: Literal["API", "MANUAL"] | None = None,
) -> SourcePage:
    cur = decode_cursor(cursor, ("c", "i"))
    scopes = granting_scopes(ctx.assignments, ctx.grants, "source.read", ctx.org.organisation_code)
    async with db.session() as s:
        items, more = await sources.list_sources(
            s,
            ctx.org.organisation_id,
            scopes=scopes,
            active=active,
            source_type=source_type,
            after=(cur["c"], uuid.UUID(cur["i"])) if cur else None,
            limit=limit,
        )
    nxt = (
        encode_cursor({"c": items[-1].source_code, "i": str(items[-1].id)})
        if more and items
        else None
    )
    return SourcePage(items=[source_dto(i) for i in items], next_cursor=nxt)


@router.post("/api/v1/sources", status_code=201, response_model=SourceDto)
async def register_source(
    request: Request, body: SourceCreate, db: DbDep, ctx: AuthzContext = require("source.admin")
) -> SourceDto:
    settings: Settings = request.app.state.settings
    binding = body.identity_binding
    async with db.unit_of_work() as s:
        known = await configuration.program_markets(s, ctx.org.organisation_id)
        record = await sources.register(
            s,
            organisation_id=ctx.org.organisation_id,
            cmd=RegisterCommand(
                source_code=body.source_code,
                source_type=body.source_type,
                is_synthetic=body.is_synthetic,
                identity_issuer=binding.issuer if binding else None,
                identity_client_id=binding.client_id if binding else None,
                grants=tuple((g.program_code, g.market_code) for g in body.program_grants),
                reason_code=body.reason_code,
            ),
            actor=_actor(ctx),
            trusted_issuer=settings.auth_issuer,
            staff_clients=settings.auth_staff_clients,
            known_programs=known,
            writer=ctx.org.writer,
            now=request.app.state.clock.now(),
        )
    return source_dto(record)


async def _visible(
    request: Request, db: DbDep, ctx: AuthzContext, source_id: uuid.UUID, permission: str
) -> SourceRecord:
    async with db.session() as s:
        record = await sources.get_source(s, ctx.org.organisation_id, source_id)
    if record is None:
        raise ProblemError(404, "NOT_FOUND")
    await enforce_resource_scope(request, db, ctx, permission, _resource(ctx, record))
    return record


@router.get("/api/v1/sources/{source_id}", response_model=SourceDto)
async def get_source(
    request: Request, source_id: uuid.UUID, db: DbDep, ctx: AuthzContext = require("source.read")
) -> SourceDto:
    return source_dto(await _visible(request, db, ctx, source_id, "source.read"))


@router.post("/api/v1/sources/{source_id}/program-grants", response_model=SourceDto)
async def replace_source_program_grants(
    request: Request,
    source_id: uuid.UUID,
    body: SourceProgramGrantsCommand,
    db: DbDep,
    ctx: AuthzContext = require("source.admin"),
) -> SourceDto:
    await _visible(request, db, ctx, source_id, "source.admin")
    async with db.unit_of_work() as s:
        known = await configuration.program_markets(s, ctx.org.organisation_id)
        record = await sources.replace_grants(
            s,
            organisation_id=ctx.org.organisation_id,
            source_id=source_id,
            grants=tuple((g.program_code, g.market_code) for g in body.program_grants),
            reason_code=body.reason_code,
            expected_row_version=body.expected_row_version,
            known_programs=known,
            actor=_actor(ctx),
            writer=ctx.org.writer,
            now=request.app.state.clock.now(),
        )
    return source_dto(record)


@router.post("/api/v1/sources/{source_id}/status", response_model=SourceDto)
async def set_source_status(
    request: Request,
    source_id: uuid.UUID,
    body: SourceStatusCommand,
    db: DbDep,
    ctx: AuthzContext = require("source.admin"),
) -> SourceDto:
    await _visible(request, db, ctx, source_id, "source.admin")
    async with db.unit_of_work() as s:
        record = await sources.set_status(
            s,
            organisation_id=ctx.org.organisation_id,
            source_id=source_id,
            active=body.active,
            reason_code=body.reason_code,
            expected_row_version=body.expected_row_version,
            actor=_actor(ctx),
            writer=ctx.org.writer,
            now=request.app.state.clock.now(),
        )
    return source_dto(record)

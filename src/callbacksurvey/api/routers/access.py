"""Access administration (AC-F001-005/007/008/019)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.api.deps import (
    AuthzContext,
    DbDep,
    _audit_separately,
    get_catalogue,
    require,
)
from callbacksurvey.api.schemas import (
    GrantDto,
    PermissionItem,
    PermissionList,
    RevokeCommand,
    RoleAssignmentCreate,
    RoleAssignmentDto,
    RoleAssignmentPage,
    RoleCatalogue,
    RoleCode,
    RoleDto,
    ScopeDto,
    SodRuleDto,
)
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.core.pagination import MAX_LIMIT, decode_cursor, encode_cursor
from callbacksurvey.modules.access.models import Principal, RoleAssignment
from callbacksurvey.modules.access.scope import Scope
from callbacksurvey.modules.access.service import (
    CreateCommand,
    SodViolationError,
    create_assignment,
    revoke_assignment,
    scope_of,
    status_of,
)
from callbacksurvey.modules.audit.writer import AuditEntry

router = APIRouter()
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]


def scope_dto(s: Scope) -> ScopeDto:
    return ScopeDto(
        organisation_code=s.organisation_code,
        market_codes=list(s.market_codes) if s.market_codes is not None else None,
        program_codes=list(s.program_codes) if s.program_codes is not None else None,
        source_codes=list(s.source_codes) if s.source_codes is not None else None,
    )


async def assignment_dto(
    session: AsyncSession, a: RoleAssignment, org_code: str, now: datetime
) -> RoleAssignmentDto:
    principal = await session.get(Principal, a.principal_id)
    assert principal is not None  # noqa: S101 - FK guarantees presence
    return RoleAssignmentDto(
        assignment_id=a.id,
        principal_type=principal.principal_type,
        principal_ref=principal.external_ref,
        role_code=a.role_code,
        scope=scope_dto(scope_of(a, org_code)),
        status=status_of(a, now),
        granted_by=a.granted_by,
        granted_at=a.granted_at,
        expires_at=a.expires_at,
        revoked_by=a.revoked_by,
        revoked_at=a.revoked_at,
        row_version=a.row_version,
    )


@router.get("/api/v1/access/permissions", response_model=PermissionList)
async def list_permissions(
    request: Request, db: DbDep, _: AuthzContext = require("access.read")
) -> PermissionList:
    cat = await get_catalogue(request, db)
    return PermissionList(
        items=[
            PermissionItem(
                code=p.code,
                description=p.description,
                enforced_from_checkpoint=p.enforced_from_checkpoint,
            )
            for p in cat.permissions
        ]
    )


@router.get("/api/v1/access/roles", response_model=RoleCatalogue)
async def list_roles(
    request: Request, db: DbDep, _: AuthzContext = require("access.read")
) -> RoleCatalogue:
    cat = await get_catalogue(request, db)
    idx = cat.index
    return RoleCatalogue(
        roles=[
            RoleDto(
                code=r.code,
                description=r.description,
                grants=[
                    GrantDto(
                        permission=g.permission,
                        scope_level=g.scope_level,
                        staging_only=g.staging_only,
                    )
                    for g in sorted(idx.get(r.code, {}).values(), key=lambda g: g.permission)
                ],
            )
            for r in cat.roles
        ],
        sod_rules=[SodRuleDto(id=s.id, description=s.description) for s in cat.sod_rules],
    )


@router.get("/api/v1/access/role-assignments", response_model=RoleAssignmentPage)
async def list_role_assignments(
    request: Request,
    db: DbDep,
    ctx: AuthzContext = require("access.read"),
    cursor: Annotated[str | None, Query(max_length=512)] = None,
    limit: Limit = 25,
    principal_ref: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    role_code: RoleCode | None = None,
    status: Literal["ACTIVE", "REVOKED", "EXPIRED"] | None = None,
) -> RoleAssignmentPage:
    now = request.app.state.clock.now()
    cur = decode_cursor(cursor, ("t", "i"))
    q = (
        select(RoleAssignment)
        .join(Principal, Principal.id == RoleAssignment.principal_id)
        .where(RoleAssignment.organisation_id == ctx.org.organisation_id)
    )
    if principal_ref:
        q = q.where(Principal.external_ref == principal_ref)
    if role_code:
        q = q.where(RoleAssignment.role_code == role_code)
    if status == "REVOKED":
        q = q.where(RoleAssignment.revoked_at.is_not(None))
    elif status == "EXPIRED":
        q = q.where(RoleAssignment.revoked_at.is_(None), RoleAssignment.expires_at <= now)
    elif status == "ACTIVE":
        q = q.where(
            RoleAssignment.revoked_at.is_(None),
            or_(RoleAssignment.expires_at.is_(None), RoleAssignment.expires_at > now),
        )
    if cur is not None:
        t = datetime.fromisoformat(cur["t"])
        q = q.where(
            or_(
                RoleAssignment.granted_at < t,
                and_(RoleAssignment.granted_at == t, RoleAssignment.id < uuid.UUID(cur["i"])),
            )
        )
    q = q.order_by(RoleAssignment.granted_at.desc(), RoleAssignment.id.desc()).limit(limit + 1)
    async with db.session() as s:
        rows = list((await s.execute(q)).scalars())
        page, more = rows[:limit], len(rows) > limit
        items = [await assignment_dto(s, r, ctx.org.organisation_code, now) for r in page]
    nxt = (
        encode_cursor({"t": page[-1].granted_at.isoformat(), "i": str(page[-1].id)})
        if (more and page)
        else None
    )
    return RoleAssignmentPage(items=items, next_cursor=nxt)


@router.post("/api/v1/access/role-assignments", status_code=201, response_model=RoleAssignmentDto)
async def create_role_assignment(
    request: Request,
    body: RoleAssignmentCreate,
    db: DbDep,
    ctx: AuthzContext = require("access.admin"),
) -> RoleAssignmentDto:
    now = request.app.state.clock.now()
    if body.scope.organisation_code != ctx.org.organisation_code:
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/scope/organisation_code", "code": "organisation_mismatch"}],
        )
    if body.expires_at is not None and body.expires_at.astimezone(UTC) <= now:
        raise ProblemError(
            422, "VALIDATION_FAILED", errors=[{"pointer": "/expires_at", "code": "must_be_future"}]
        )
    sc = body.scope
    cmd = CreateCommand(
        principal_type=body.principal_type,
        principal_ref=body.principal_ref,
        role_code=body.role_code,
        scope=Scope(
            sc.organisation_code,
            tuple(sorted(set(sc.market_codes))) if sc.market_codes else None,
            tuple(sorted(set(sc.program_codes))) if sc.program_codes else None,
            tuple(sorted(set(sc.source_codes))) if sc.source_codes else None,
        ),
        reason=body.reason,
        expires_at=body.expires_at,
    )
    try:
        async with db.unit_of_work() as s:
            a = await create_assignment(
                s,
                organisation_id=ctx.org.organisation_id,
                organisation_code=ctx.org.organisation_code,
                actor=ctx.actor,
                cmd=cmd,
                grants=ctx.grants,
                writer=ctx.org.writer,
                now=now,
            )
            dto = await assignment_dto(s, a, ctx.org.organisation_code, now)
    except SodViolationError as exc:
        await _audit_separately(
            db,
            ctx.org,
            AuditEntry(
                action="access.sod_violation_rejected",
                outcome="DENIED",
                actor_type="STAFF",
                actor_ref=ctx.principal.actor_ref,
                details={
                    "rule": exc.rule,
                    "role_code": body.role_code,
                    "principal_type": body.principal_type,
                },
            ),
        )
        raise ProblemError(409, "SOD_CONFLICT", detail=exc.rule) from None
    return dto


@router.get("/api/v1/access/role-assignments/{assignment_id}", response_model=RoleAssignmentDto)
async def get_role_assignment(
    request: Request,
    assignment_id: uuid.UUID,
    db: DbDep,
    ctx: AuthzContext = require("access.read"),
) -> RoleAssignmentDto:
    now = request.app.state.clock.now()
    async with db.session() as s:
        a = (
            await s.execute(
                select(RoleAssignment).where(
                    RoleAssignment.id == assignment_id,
                    RoleAssignment.organisation_id == ctx.org.organisation_id,
                )
            )
        ).scalar_one_or_none()
        if a is None:
            raise ProblemError(404, "NOT_FOUND")
        return await assignment_dto(s, a, ctx.org.organisation_code, now)


@router.post(
    "/api/v1/access/role-assignments/{assignment_id}/revoke", response_model=RoleAssignmentDto
)
async def revoke_role_assignment(
    request: Request,
    assignment_id: uuid.UUID,
    body: RevokeCommand,
    db: DbDep,
    ctx: AuthzContext = require("access.admin"),
) -> RoleAssignmentDto | JSONResponse:
    now = request.app.state.clock.now()
    async with db.unit_of_work() as s:
        a = await revoke_assignment(
            s,
            assignment_id=assignment_id,
            organisation_id=ctx.org.organisation_id,
            actor=ctx.actor,
            reason=body.reason,
            expected_row_version=body.expected_row_version,
            writer=ctx.org.writer,
            now=now,
        )
        return await assignment_dto(s, a, ctx.org.organisation_code, now)

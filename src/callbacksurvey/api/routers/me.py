"""GET /api/v1/me (AC-F001-006)."""

from __future__ import annotations

from fastapi import APIRouter, Request

from callbacksurvey.api.deps import AuthnCtx, DbDep
from callbacksurvey.api.routers.access import assignment_dto, scope_dto
from callbacksurvey.api.schemas import EffectivePermission, PrincipalDto
from callbacksurvey.modules.access.models import RoleAssignment
from callbacksurvey.modules.access.policy import effective_permissions

router = APIRouter()


@router.get("/api/v1/me", response_model=PrincipalDto)
async def get_me(request: Request, ctx: AuthnCtx, db: DbDep) -> PrincipalDto:
    now = request.app.state.clock.now()
    ids = [a.assignment_id for a in ctx.assignments]
    async with db.session() as s:
        from sqlalchemy import select

        rows = (
            list(
                (
                    await s.execute(
                        select(RoleAssignment)
                        .where(RoleAssignment.id.in_(ids))
                        .order_by(RoleAssignment.granted_at)
                    )
                ).scalars()
            )
            if ids
            else []
        )
        dtos = [await assignment_dto(s, r, ctx.org.organisation_code, now) for r in rows]
    eff = effective_permissions(ctx.assignments, ctx.grants)
    p = ctx.principal
    return PrincipalDto(
        principal_id=p.principal_id,
        principal_type="STAFF",
        organisation_code=ctx.org.organisation_code,
        display_name=p.display_name,
        auth_mode="SYNTHETIC" if p.auth_mode == "SYNTHETIC" else "OIDC",
        role_assignments=dtos,
        effective_permissions=[
            EffectivePermission(
                permission=k,
                scope_level=lvl,
                scopes=[scope_dto(sc) for sc in scopes],
            )
            for k, (lvl, scopes) in sorted(eff.items())
        ],
    )

"""Access service: catalogue, active assignments, role-assignment administration."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.access.models import (
    Permission,
    Principal,
    Role,
    RoleAssignment,
    RolePermission,
    SodRule,
)
from callbacksurvey.modules.access.policy import ActiveAssignment, Grant, GrantIndex, index_grants
from callbacksurvey.modules.access.scope import Scope
from callbacksurvey.modules.access.sod import check_assignment
from callbacksurvey.modules.audit.writer import AuditEntry, AuditWriter
from callbacksurvey.modules.identity.principals import upsert_principal


@dataclass(frozen=True)
class Catalogue:
    permissions: list[Permission]
    roles: list[Role]
    grants: list[Grant]
    sod_rules: list[SodRule]

    @property
    def index(self) -> GrantIndex:
        return index_grants(self.grants)


async def load_catalogue(session: AsyncSession) -> Catalogue:
    perms = list((await session.execute(select(Permission).order_by(Permission.code))).scalars())
    roles = list((await session.execute(select(Role).order_by(Role.code))).scalars())
    rps = (await session.execute(select(RolePermission))).scalars()
    grants = [Grant(r.role_code, r.permission_code, r.scope_level, r.staging_only) for r in rps]
    sod = list((await session.execute(select(SodRule).order_by(SodRule.id))).scalars())
    return Catalogue(perms, roles, grants, sod)


def scope_of(a: RoleAssignment, organisation_code: str) -> Scope:
    def tup(v: list[str] | None) -> tuple[str, ...] | None:
        return tuple(sorted(v)) if v is not None else None

    return Scope(organisation_code, tup(a.market_codes), tup(a.program_codes), tup(a.source_codes))


def status_of(a: RoleAssignment, now: datetime) -> str:
    if a.revoked_at is not None:
        return "REVOKED"
    if a.expires_at is not None and a.expires_at <= now:
        return "EXPIRED"
    return "ACTIVE"


def _active_clause(now: datetime) -> Any:
    return and_(
        RoleAssignment.revoked_at.is_(None),
        or_(RoleAssignment.expires_at.is_(None), RoleAssignment.expires_at > now),
    )


async def active_assignments(
    session: AsyncSession, principal_ids: list[uuid.UUID], organisation_code: str, now: datetime
) -> list[ActiveAssignment]:
    if not principal_ids:
        return []
    rows = (
        await session.execute(
            select(RoleAssignment).where(
                RoleAssignment.principal_id.in_(principal_ids), _active_clause(now)
            )
        )
    ).scalars()
    return [ActiveAssignment(r.id, r.role_code, scope_of(r, organisation_code)) for r in rows]


@dataclass(frozen=True)
class Actor:
    actor_ref: str
    subject: str | None  # None for SYSTEM
    groups: tuple[str, ...]


@dataclass(frozen=True)
class CreateCommand:
    principal_type: str
    principal_ref: str
    role_code: str
    scope: Scope
    reason: str
    expires_at: datetime | None


class SodViolationError(Exception):
    def __init__(self, rule: str) -> None:
        super().__init__(rule)
        self.rule = rule


def _is_self(actor: Actor, principal_type: str, principal_ref: str) -> bool:
    if actor.subject is None:
        return False
    if principal_type == "USER":
        return principal_ref == actor.subject
    return principal_ref in actor.groups


async def _lock_principal(session: AsyncSession, principal_type: str, ref: str) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"cbs-principal:{principal_type}:{ref}"},
    )


async def create_assignment(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    organisation_code: str,
    actor: Actor,
    cmd: CreateCommand,
    grants: GrantIndex,
    writer: AuditWriter,
    now: datetime,
    bootstrap: bool = False,
) -> RoleAssignment:
    if _is_self(actor, cmd.principal_type, cmd.principal_ref):
        raise ProblemError(403, "SELF_ASSIGNMENT_FORBIDDEN")
    await _lock_principal(session, cmd.principal_type, cmd.principal_ref)
    pid = await upsert_principal(session, organisation_id, cmd.principal_type, cmd.principal_ref)
    existing = await active_assignments(session, [pid], organisation_code, now)
    rule = check_assignment(cmd.role_code, cmd.scope, existing, grants)
    if rule is not None:
        raise SodViolationError(rule)
    digest = cmd.scope.digest()
    if any(a.role_code == cmd.role_code and a.scope.digest() == digest for a in existing):
        raise ProblemError(409, "DUPLICATE_ASSIGNMENT")
    a = RoleAssignment(
        id=uuid.uuid4(),
        organisation_id=organisation_id,
        principal_id=pid,
        role_code=cmd.role_code,
        market_codes=list(cmd.scope.market_codes) if cmd.scope.market_codes is not None else None,
        program_codes=list(cmd.scope.program_codes)
        if cmd.scope.program_codes is not None
        else None,
        source_codes=list(cmd.scope.source_codes) if cmd.scope.source_codes is not None else None,
        scope_digest=digest,
        reason=cmd.reason,
        granted_by=actor.actor_ref,
        granted_at=now,
        expires_at=cmd.expires_at,
        row_version=0,
    )
    session.add(a)
    try:
        await session.flush()
    except IntegrityError:
        raise ProblemError(409, "DUPLICATE_ASSIGNMENT") from None
    details: dict[str, Any] = {
        "assignment_id": str(a.id),
        "role_code": a.role_code,
        "principal_type": cmd.principal_type,
        "scope": {
            "market_codes": cmd.scope.market_codes and list(cmd.scope.market_codes),
            "program_codes": cmd.scope.program_codes and list(cmd.scope.program_codes),
            "source_codes": cmd.scope.source_codes and list(cmd.scope.source_codes),
        },
    }
    if bootstrap:
        details["bootstrap"] = True
    await writer.append(
        session,
        AuditEntry(
            action="access.role_assignment.created",
            outcome="SUCCEEDED",
            actor_type="SYSTEM" if actor.subject is None else "STAFF",
            actor_ref=actor.actor_ref,
            entity_type="role_assignment",
            entity_ref=str(a.id),
            details=details,
        ),
    )
    return a


async def revoke_assignment(
    session: AsyncSession,
    *,
    assignment_id: uuid.UUID,
    organisation_id: uuid.UUID,
    actor: Actor,
    reason: str,
    expected_row_version: int,
    writer: AuditWriter,
    now: datetime,
) -> RoleAssignment:
    a = (
        await session.execute(
            select(RoleAssignment)
            .where(
                RoleAssignment.id == assignment_id,
                RoleAssignment.organisation_id == organisation_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if a is None:
        raise ProblemError(404, "NOT_FOUND")
    principal = await session.get(Principal, a.principal_id)
    if principal is not None and _is_self(actor, principal.principal_type, principal.external_ref):
        raise ProblemError(403, "SELF_ASSIGNMENT_FORBIDDEN")
    if a.revoked_at is not None:
        raise ProblemError(409, "ALREADY_REVOKED")
    if a.row_version != expected_row_version:
        raise ProblemError(409, "VERSION_CONFLICT")
    a.revoked_at, a.revoked_by, a.revoke_reason = now, actor.actor_ref, reason
    a.row_version += 1
    await session.flush()
    await writer.append(
        session,
        AuditEntry(
            action="access.role_assignment.revoked",
            outcome="SUCCEEDED",
            actor_type="STAFF",
            actor_ref=actor.actor_ref,
            entity_type="role_assignment",
            entity_ref=str(a.id),
            details={
                "assignment_id": str(a.id),
                "role_code": a.role_code,
                "row_version": a.row_version,
            },
        ),
    )
    return a


async def count_active_admins(session: AsyncSession, now: datetime) -> int:
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(RoleAssignment)
                .where(RoleAssignment.role_code == "PLATFORM_ADMIN", _active_clause(now))
            )
        ).scalar_one()
    )

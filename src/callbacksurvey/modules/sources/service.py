"""Source registry service (access-control-model.md §8; F002 AC-F002-003/017/028).

Bindings are looked up per request (no cache) so that a disable takes effect immediately.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, and_, delete, false, or_, select, true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.access.scope import Scope
from callbacksurvey.modules.audit.writer import AuditEntry, AuditWriter
from callbacksurvey.modules.sources.models import SourceProgramGrant, SourceSystem

Grant = tuple[str, str]  # (program_code, market_code)


@dataclass(frozen=True)
class SourceRecord:
    id: uuid.UUID
    source_code: str
    source_type: str
    is_synthetic: bool
    active: bool
    identity_issuer: str | None
    identity_client_id: str | None
    grants: tuple[Grant, ...]
    row_version: int
    created_at: datetime
    updated_at: datetime

    def has_grant(self, program_code: str, market_code: str) -> bool:
        return (program_code, market_code) in self.grants


@dataclass(frozen=True)
class Actor:
    actor_type: str  # STAFF | SYSTEM
    actor_ref: str


@dataclass(frozen=True)
class RegisterCommand:
    source_code: str
    source_type: str
    is_synthetic: bool
    identity_issuer: str | None
    identity_client_id: str | None
    grants: tuple[Grant, ...]
    reason_code: str


def _validation(pointer: str, code: str) -> ProblemError:
    return ProblemError(422, "VALIDATION_FAILED", errors=[{"pointer": pointer, "code": code}])


async def _grants(
    session: AsyncSession, source_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[Grant]]:
    out: dict[uuid.UUID, list[Grant]] = {sid: [] for sid in source_ids}
    if not source_ids:
        return out
    rows = await session.execute(
        select(SourceProgramGrant).where(SourceProgramGrant.source_id.in_(source_ids))
    )
    for g in rows.scalars():
        out[g.source_id].append((g.program_code, g.market_code))
    return out


def _record(s: SourceSystem, grants: list[Grant]) -> SourceRecord:
    return SourceRecord(
        id=s.id,
        source_code=s.source_code,
        source_type=s.source_type,
        is_synthetic=s.is_synthetic,
        active=s.active,
        identity_issuer=s.identity_issuer,
        identity_client_id=s.identity_client_id,
        grants=tuple(sorted(grants)),
        row_version=s.row_version,
        created_at=s.created_at,
        updated_at=s.updated_at,
    )


async def find_by_binding(
    session: AsyncSession, organisation_id: uuid.UUID, issuer: str, client_id: str
) -> SourceRecord | None:
    s = (
        await session.execute(
            select(SourceSystem).where(
                SourceSystem.organisation_id == organisation_id,
                SourceSystem.identity_issuer == issuer,
                SourceSystem.identity_client_id == client_id,
            )
        )
    ).scalar_one_or_none()
    if s is None:
        return None
    return _record(s, (await _grants(session, [s.id]))[s.id])


async def get_source(
    session: AsyncSession, organisation_id: uuid.UUID, source_id: uuid.UUID
) -> SourceRecord | None:
    s = (
        await session.execute(
            select(SourceSystem).where(
                SourceSystem.organisation_id == organisation_id, SourceSystem.id == source_id
            )
        )
    ).scalar_one_or_none()
    return None if s is None else _record(s, (await _grants(session, [s.id]))[s.id])


async def get_by_code(
    session: AsyncSession, organisation_id: uuid.UUID, source_code: str
) -> SourceRecord | None:
    s = (
        await session.execute(
            select(SourceSystem).where(
                SourceSystem.organisation_id == organisation_id,
                SourceSystem.source_code == source_code,
            )
        )
    ).scalar_one_or_none()
    return None if s is None else _record(s, (await _grants(session, [s.id]))[s.id])


def source_scope_predicate(scopes: list[Scope] | None) -> ColumnElement[bool]:
    """`None` = organisation-wide. Otherwise OR of each assignment's source restriction."""
    if scopes is None:
        return true()
    if not scopes:
        return false()
    parts: list[ColumnElement[bool]] = []
    for sc in scopes:
        parts.append(
            true() if sc.source_codes is None else SourceSystem.source_code.in_(sc.source_codes)
        )
    return or_(*parts)


async def list_sources(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    *,
    scopes: list[Scope] | None,
    active: bool | None,
    source_type: str | None,
    after: tuple[str, uuid.UUID] | None,
    limit: int,
) -> tuple[list[SourceRecord], bool]:
    q = select(SourceSystem).where(
        SourceSystem.organisation_id == organisation_id, source_scope_predicate(scopes)
    )
    if active is not None:
        q = q.where(SourceSystem.active.is_(active))
    if source_type is not None:
        q = q.where(SourceSystem.source_type == source_type)
    if after is not None:
        q = q.where(
            or_(
                SourceSystem.source_code > after[0],
                and_(SourceSystem.source_code == after[0], SourceSystem.id > after[1]),
            )
        )
    rows = list(
        (
            await session.execute(
                q.order_by(SourceSystem.source_code, SourceSystem.id).limit(limit + 1)
            )
        ).scalars()
    )
    page = rows[:limit]
    grants = await _grants(session, [r.id for r in page])
    return [_record(r, grants[r.id]) for r in page], len(rows) > limit


def _grant_labels(grants: Sequence[Grant]) -> list[str]:
    return [f"{p}/{m}" for p, m in sorted(grants)]


async def register(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    cmd: RegisterCommand,
    actor: Actor,
    trusted_issuer: str,
    staff_clients: Sequence[str],
    known_programs: set[Grant],
    writer: AuditWriter,
    now: datetime,
) -> SourceRecord:
    if not cmd.is_synthetic:
        raise _validation("/is_synthetic", "real_traffic_not_authorised")
    has_binding = cmd.identity_client_id is not None
    if cmd.source_type == "API" and not has_binding:
        raise _validation("/identity_binding", "binding_required")
    if cmd.source_type == "MANUAL" and has_binding:
        raise _validation("/identity_binding", "binding_not_allowed")
    if has_binding and cmd.identity_issuer != trusted_issuer:
        raise _validation("/identity_binding/issuer", "issuer_not_trusted")
    if has_binding and cmd.identity_client_id in set(staff_clients):
        raise ProblemError(409, "IDENTITY_BINDING_CONFLICT")
    for i, g in enumerate(cmd.grants):
        if g not in known_programs:
            raise _validation(f"/program_grants/{i}", "unknown_program")
    if len(set(cmd.grants)) != len(cmd.grants):
        raise _validation("/program_grants", "duplicate_grant")
    if await get_by_code(session, organisation_id, cmd.source_code) is not None:
        raise ProblemError(409, "DUPLICATE_SOURCE")
    if (
        cmd.identity_issuer
        and cmd.identity_client_id
        and await find_by_binding(
            session, organisation_id, cmd.identity_issuer, cmd.identity_client_id
        )
    ):
        raise ProblemError(409, "IDENTITY_BINDING_CONFLICT")
    s = SourceSystem(
        id=uuid.uuid4(),
        organisation_id=organisation_id,
        source_code=cmd.source_code,
        source_type=cmd.source_type,
        is_synthetic=cmd.is_synthetic,
        active=True,
        identity_issuer=cmd.identity_issuer,
        identity_client_id=cmd.identity_client_id,
        row_version=0,
        created_at=now,
        created_by=actor.actor_ref,
        updated_at=now,
        updated_by=actor.actor_ref,
    )
    session.add(s)
    try:
        await session.flush()
    except IntegrityError:
        raise ProblemError(409, "DUPLICATE_SOURCE") from None
    for p, m in cmd.grants:
        session.add(
            SourceProgramGrant(
                source_id=s.id,
                program_code=p,
                market_code=m,
                granted_at=now,
                granted_by=actor.actor_ref,
            )
        )
    await session.flush()
    await writer.append(
        session,
        AuditEntry(
            action="source.registered",
            outcome="SUCCEEDED",
            actor_type=actor.actor_type,
            actor_ref=actor.actor_ref,
            entity_type="source_system",
            entity_ref=str(s.id),
            details={
                "source_id": str(s.id),
                "source_code": s.source_code,
                "source_type": s.source_type,
                "reason_code": cmd.reason_code,
                "program_grants": _grant_labels(cmd.grants),
            },
        ),
    )
    return _record(s, list(cmd.grants))


async def _lock(
    session: AsyncSession, organisation_id: uuid.UUID, source_id: uuid.UUID
) -> SourceSystem:
    s = (
        await session.execute(
            select(SourceSystem)
            .where(SourceSystem.organisation_id == organisation_id, SourceSystem.id == source_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if s is None:
        raise ProblemError(404, "NOT_FOUND")
    return s


async def replace_grants(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    source_id: uuid.UUID,
    grants: tuple[Grant, ...],
    reason_code: str,
    expected_row_version: int,
    known_programs: set[Grant],
    actor: Actor,
    writer: AuditWriter,
    now: datetime,
) -> SourceRecord:
    s = await _lock(session, organisation_id, source_id)
    if s.row_version != expected_row_version:
        raise ProblemError(409, "VERSION_CONFLICT")
    for i, g in enumerate(grants):
        if g not in known_programs:
            raise _validation(f"/program_grants/{i}", "unknown_program")
    if len(set(grants)) != len(grants):
        raise _validation("/program_grants", "duplicate_grant")
    await session.execute(delete(SourceProgramGrant).where(SourceProgramGrant.source_id == s.id))
    for p, m in grants:
        session.add(
            SourceProgramGrant(
                source_id=s.id,
                program_code=p,
                market_code=m,
                granted_at=now,
                granted_by=actor.actor_ref,
            )
        )
    s.row_version += 1
    s.updated_at, s.updated_by = now, actor.actor_ref
    await session.flush()
    await writer.append(
        session,
        AuditEntry(
            action="source.program_grants_changed",
            outcome="SUCCEEDED",
            actor_type=actor.actor_type,
            actor_ref=actor.actor_ref,
            entity_type="source_system",
            entity_ref=str(s.id),
            details={
                "source_id": str(s.id),
                "source_code": s.source_code,
                "reason_code": reason_code,
                "program_grants": _grant_labels(grants),
                "row_version": s.row_version,
            },
        ),
    )
    return _record(s, list(grants))


async def set_status(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    source_id: uuid.UUID,
    active: bool,
    reason_code: str,
    expected_row_version: int,
    actor: Actor,
    writer: AuditWriter,
    now: datetime,
) -> SourceRecord:
    s = await _lock(session, organisation_id, source_id)
    if s.row_version != expected_row_version:
        raise ProblemError(409, "VERSION_CONFLICT")
    s.active = active
    s.row_version += 1
    s.updated_at, s.updated_by = now, actor.actor_ref
    await session.flush()
    await writer.append(
        session,
        AuditEntry(
            action="source.status_changed",
            outcome="SUCCEEDED",
            actor_type=actor.actor_type,
            actor_ref=actor.actor_ref,
            entity_type="source_system",
            entity_ref=str(s.id),
            details={
                "source_id": str(s.id),
                "source_code": s.source_code,
                "reason_code": reason_code,
                "active": active,
                "row_version": s.row_version,
            },
        ),
    )
    return _record(s, (await _grants(session, [s.id]))[s.id])


async def program_is_granted(
    session: AsyncSession, organisation_id: uuid.UUID, program_code: str, market_code: str
) -> bool:
    """True while any active source may submit requests for the program (retire check, CP-03)."""
    row = await session.execute(
        select(SourceProgramGrant.source_id)
        .join(SourceSystem, SourceSystem.id == SourceProgramGrant.source_id)
        .where(
            SourceSystem.organisation_id == organisation_id,
            SourceSystem.active.is_(True),
            SourceProgramGrant.program_code == program_code,
            SourceProgramGrant.market_code == market_code,
        )
        .limit(1)
    )
    return row.first() is not None

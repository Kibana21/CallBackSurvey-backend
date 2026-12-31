"""Authenticated staff principal context."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.modules.access.models import Principal


@dataclass(frozen=True)
class StaffPrincipal:
    principal_id: uuid.UUID
    subject: str
    groups: tuple[str, ...]
    display_name: str | None
    auth_mode: str  # OIDC | SYNTHETIC
    group_principal_ids: tuple[uuid.UUID, ...] = field(default_factory=tuple)

    @property
    def actor_ref(self) -> str:
        return f"principal:{self.principal_id}"


async def upsert_principal(
    session: AsyncSession, organisation_id: uuid.UUID, principal_type: str, external_ref: str
) -> uuid.UUID:
    stmt = (
        insert(Principal)
        .values(
            id=uuid.uuid4(),
            organisation_id=organisation_id,
            principal_type=principal_type,
            external_ref=external_ref,
        )
        .on_conflict_do_nothing(
            index_elements=["organisation_id", "principal_type", "external_ref"]
        )
    )
    await session.execute(stmt)
    pid = (
        await session.execute(
            select(Principal.id).where(
                Principal.organisation_id == organisation_id,
                Principal.principal_type == principal_type,
                Principal.external_ref == external_ref,
            )
        )
    ).scalar_one()
    return pid


async def group_ids(
    session: AsyncSession, organisation_id: uuid.UUID, groups: tuple[str, ...]
) -> tuple[uuid.UUID, ...]:
    if not groups:
        return ()
    rows = await session.execute(
        select(Principal.id).where(
            Principal.organisation_id == organisation_id,
            Principal.principal_type == "GROUP",
            Principal.external_ref.in_(groups),
        )
    )
    return tuple(r[0] for r in rows)

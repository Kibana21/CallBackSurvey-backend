"""Organisation bootstrap and lookup (single enterprise organisation, ADR-013)."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.modules.organisation.models import Organisation


async def get_by_code(session: AsyncSession, code: str) -> Organisation | None:
    result = await session.execute(
        select(Organisation).where(Organisation.organisation_code == code)
    )
    return result.scalar_one_or_none()


async def ensure_organisation(session: AsyncSession, code: str, name: str) -> Organisation:
    """Idempotent: create the organisation if missing (no-op otherwise)."""
    existing = await get_by_code(session, code)
    if existing is not None:
        return existing
    others = (await session.execute(select(Organisation.id))).first()
    if others is not None:
        raise ValueError("a different organisation already exists (single organisation, ADR-013)")
    org = Organisation(id=uuid.uuid4(), organisation_code=code, name=name, active=True)
    session.add(org)
    await session.flush()
    return org

"""Outbox writer (ADR-011). Records are written in the caller's transaction; nothing publishes
them in CP-02 (the relay arrives with TaskIQ, planned CP-06)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.modules.outbox.models import OutboxEvent


async def enqueue(session: AsyncSession, envelope: dict[str, Any], now: datetime) -> None:
    session.add(
        OutboxEvent(
            event_id=uuid.UUID(envelope["event_id"]),
            aggregate_type=envelope["aggregate_type"],
            aggregate_id=uuid.UUID(envelope["aggregate_id"]),
            aggregate_version=envelope["aggregate_version"],
            event_type=envelope["event_type"],
            schema_version=envelope["schema_version"],
            envelope=envelope,
            available_at=now,
        )
    )

"""Audit chain bootstrap, verification over the database, and checkpoints."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.modules.audit.canonical import GENESIS_HASH
from callbacksurvey.modules.audit.models import AuditChainHead, AuditCheckpoint, AuditEvent
from callbacksurvey.modules.audit.verifier import StoredEvent, VerificationOutcome, verify_events
from callbacksurvey.modules.audit.writer import chain_id_for

MAX_VERIFY_RANGE = 100_000
BATCH = 1000


class VerificationRangeError(ValueError):
    pass


@dataclass(frozen=True)
class VerificationResult:
    verification_id: uuid.UUID
    chain_id: str
    status: str
    from_sequence: int
    to_sequence: int
    checked_count: int
    first_broken_sequence: int | None
    failure_reason: str | None
    latest_checkpoint_sequence: int | None
    latest_checkpoint_anchored: bool
    verified_at: datetime


async def ensure_chain(session: AsyncSession, organisation_id: uuid.UUID, code: str) -> None:
    chain = chain_id_for(code)
    if await session.get(AuditChainHead, chain) is None:
        session.add(
            AuditChainHead(
                chain_id=chain,
                organisation_id=organisation_id,
                last_sequence=0,
                last_hash=GENESIS_HASH,
                row_version=0,
            )
        )
        await session.flush()


def _stored(e: AuditEvent) -> StoredEvent:
    return StoredEvent(
        audit_event_id=str(e.audit_event_id),
        organisation_id=str(e.organisation_id),
        chain_id=e.chain_id,
        sequence=e.sequence,
        occurred_at=e.occurred_at,
        actor_type=e.actor_type,
        actor_ref=e.actor_ref,
        action=e.action,
        entity_type=e.entity_type,
        entity_ref=e.entity_ref,
        outcome=e.outcome,
        correlation_id=e.correlation_id,
        details=e.details,
        hash_version=e.hash_version,
        prev_hash=e.prev_hash,
        hash=e.hash,
    )


async def _stream(
    session: AsyncSession, chain: str, start: int, end: int
) -> AsyncIterator[StoredEvent]:
    cursor = start
    while cursor <= end:
        rows = (
            (
                await session.execute(
                    select(AuditEvent)
                    .where(
                        AuditEvent.chain_id == chain,
                        AuditEvent.sequence >= cursor,
                        AuditEvent.sequence <= end,
                    )
                    .order_by(AuditEvent.sequence)
                    .limit(BATCH)
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return
        for r in rows:
            yield _stored(r)
        cursor = rows[-1].sequence + 1


async def verify_chain(
    session: AsyncSession,
    chain: str,
    from_sequence: int | None,
    to_sequence: int | None,
    now: datetime,
) -> VerificationResult:
    head = await session.get(AuditChainHead, chain)
    if head is None:
        raise VerificationRangeError("unknown chain")
    start = from_sequence or 1
    end = min(to_sequence if to_sequence is not None else head.last_sequence, head.last_sequence)
    if end - start + 1 > MAX_VERIFY_RANGE:
        raise VerificationRangeError("range exceeds 100000 events")
    if start > 1:
        prev_row = (
            await session.execute(
                select(AuditEvent.hash).where(
                    AuditEvent.chain_id == chain, AuditEvent.sequence == start - 1
                )
            )
        ).scalar_one_or_none()
        expected_prev = prev_row if prev_row is not None else "missing"
    else:
        expected_prev = GENESIS_HASH
    cps = {
        c.sequence: c.hash
        for c in (
            await session.execute(
                select(AuditCheckpoint).where(
                    AuditCheckpoint.chain_id == chain,
                    AuditCheckpoint.sequence >= start,
                    AuditCheckpoint.sequence <= end,
                )
            )
        ).scalars()
    }
    events = [e async for e in _stream(session, chain, start, end)]
    outcome: VerificationOutcome = verify_events(
        events,
        from_sequence=start,
        to_sequence=end,
        expected_prev_hash=expected_prev,
        checkpoints=cps,
        head_sequence=head.last_sequence,
        head_hash=head.last_hash,
    )
    latest = (
        await session.execute(
            select(AuditCheckpoint)
            .where(AuditCheckpoint.chain_id == chain)
            .order_by(AuditCheckpoint.sequence.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return VerificationResult(
        verification_id=uuid.uuid4(),
        chain_id=chain,
        status=outcome.status,
        from_sequence=start,
        to_sequence=max(end, 0),
        checked_count=outcome.checked_count,
        first_broken_sequence=outcome.first_broken_sequence,
        failure_reason=outcome.failure_reason,
        latest_checkpoint_sequence=latest.sequence if latest else None,
        latest_checkpoint_anchored=bool(latest and latest.anchor_state != "NOT_ANCHORED"),
        verified_at=now,
    )


async def create_checkpoint(session: AsyncSession, chain: str) -> AuditCheckpoint | None:
    """Time-based checkpoint of the current chain tip (idempotent per sequence)."""
    head = (
        await session.execute(
            select(AuditChainHead).where(AuditChainHead.chain_id == chain).with_for_update()
        )
    ).scalar_one()
    if head.last_sequence == 0:
        return None
    existing = (
        await session.execute(
            select(AuditCheckpoint).where(
                AuditCheckpoint.chain_id == chain, AuditCheckpoint.sequence == head.last_sequence
            )
        )
    ).scalar_one_or_none()
    if existing:
        return existing
    cp = AuditCheckpoint(
        id=uuid.uuid4(), chain_id=chain, sequence=head.last_sequence, hash=head.last_hash
    )
    session.add(cp)
    await session.flush()
    return cp

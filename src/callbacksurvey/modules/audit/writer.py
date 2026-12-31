"""Audit writer (audit-integrity.md §4).

Call `append` as the LAST statement of the business unit of work: it locks the chain head
(`SELECT ... FOR UPDATE`), so the lock is held only briefly and lock ordering stays
deadlock-free. If the append fails, the surrounding transaction (and business change) rolls back.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.core.clock import Clock, SystemClock
from callbacksurvey.core.correlation import current_correlation_id
from callbacksurvey.modules.audit.actions import ACTOR_TYPES, OUTCOMES, validate_details
from callbacksurvey.modules.audit.canonical import HASH_VERSION, compute_hash, record_for_hash
from callbacksurvey.modules.audit.models import AuditChainHead, AuditCheckpoint, AuditEvent


def chain_id_for(organisation_code: str) -> str:
    return f"org:{organisation_code}"


@dataclass(frozen=True)
class AuditEntry:
    action: str
    outcome: str
    actor_type: str
    actor_ref: str | None
    entity_type: str | None = None
    entity_ref: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


class AuditChainMissingError(RuntimeError):
    pass


class AuditWriter:
    def __init__(
        self,
        organisation_id: uuid.UUID,
        organisation_code: str,
        checkpoint_every: int = 1000,
        clock: Clock | None = None,
    ) -> None:
        self.organisation_id = organisation_id
        self.chain_id = chain_id_for(organisation_code)
        self.checkpoint_every = checkpoint_every
        self.clock = clock or SystemClock()

    async def append(self, session: AsyncSession, entry: AuditEntry) -> AuditEvent:
        if entry.actor_type not in ACTOR_TYPES or entry.outcome not in OUTCOMES:
            raise ValueError("invalid actor type or outcome")
        validate_details(entry.action, entry.details)
        head = (
            await session.execute(
                select(AuditChainHead)
                .where(AuditChainHead.chain_id == self.chain_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if head is None:
            raise AuditChainMissingError("audit chain head missing; bootstrap the organisation")
        sequence = head.last_sequence + 1
        event_id = uuid.uuid4()
        occurred_at = self.clock.now()
        correlation_id = current_correlation_id()
        record = record_for_hash(
            audit_event_id=str(event_id),
            organisation_id=str(self.organisation_id),
            chain_id=self.chain_id,
            sequence=sequence,
            occurred_at=occurred_at,
            actor_type=entry.actor_type,
            actor_ref=entry.actor_ref,
            action=entry.action,
            entity_type=entry.entity_type,
            entity_ref=entry.entity_ref,
            outcome=entry.outcome,
            correlation_id=correlation_id,
            details=entry.details,
            hash_version=HASH_VERSION,
            prev_hash=head.last_hash,
        )
        digest = compute_hash(record)
        event = AuditEvent(
            audit_event_id=event_id,
            organisation_id=self.organisation_id,
            chain_id=self.chain_id,
            sequence=sequence,
            occurred_at=occurred_at,
            actor_type=entry.actor_type,
            actor_ref=entry.actor_ref,
            action=entry.action,
            entity_type=entry.entity_type,
            entity_ref=entry.entity_ref,
            outcome=entry.outcome,
            correlation_id=correlation_id,
            details=entry.details,
            hash_version=HASH_VERSION,
            prev_hash=head.last_hash,
            hash=digest,
        )
        session.add(event)
        head.last_sequence = sequence
        head.last_hash = digest
        head.row_version += 1
        if sequence % self.checkpoint_every == 0:
            session.add(
                AuditCheckpoint(
                    id=uuid.uuid4(), chain_id=self.chain_id, sequence=sequence, hash=digest
                )
            )
        await session.flush()
        return event

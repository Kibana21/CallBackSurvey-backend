"""Hash-chain verification (audit-integrity.md §5). The core is a pure function."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from callbacksurvey.modules.audit.canonical import compute_hash, record_for_hash


@dataclass(frozen=True)
class StoredEvent:
    audit_event_id: str
    organisation_id: str
    chain_id: str
    sequence: int
    occurred_at: Any
    actor_type: str
    actor_ref: str | None
    action: str
    entity_type: str | None
    entity_ref: str | None
    outcome: str
    correlation_id: str
    details: dict[str, Any]
    hash_version: int
    prev_hash: str
    hash: str


@dataclass(frozen=True)
class VerificationOutcome:
    status: str  # VALID | BROKEN
    checked_count: int
    first_broken_sequence: int | None
    failure_reason: str | None


def recompute(e: StoredEvent) -> str:
    return compute_hash(
        record_for_hash(
            audit_event_id=e.audit_event_id,
            organisation_id=e.organisation_id,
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
        )
    )


def verify_events(
    events: Iterable[StoredEvent],
    *,
    from_sequence: int,
    to_sequence: int,
    expected_prev_hash: str,
    checkpoints: dict[int, str],
    head_sequence: int,
    head_hash: str,
) -> VerificationOutcome:
    expected_seq = from_sequence
    prev = expected_prev_hash
    count = 0

    def broken(seq: int, reason: str) -> VerificationOutcome:
        return VerificationOutcome("BROKEN", count, seq, reason)

    for e in events:
        if e.sequence != expected_seq:
            return broken(expected_seq, "SEQUENCE_GAP")
        if e.prev_hash != prev:
            return broken(e.sequence, "PREV_HASH_MISMATCH")
        actual = recompute(e)
        if actual != e.hash:
            return broken(e.sequence, "HASH_MISMATCH")
        cp = checkpoints.get(e.sequence)
        if cp is not None and cp != e.hash:
            return broken(e.sequence, "CHECKPOINT_MISMATCH")
        count += 1
        prev = e.hash
        expected_seq += 1
    if expected_seq <= to_sequence:
        return broken(expected_seq, "SEQUENCE_GAP")
    if to_sequence == head_sequence and to_sequence >= from_sequence and prev != head_hash:
        return broken(to_sequence, "HEAD_MISMATCH")
    return VerificationOutcome("VALID", count, None, None)

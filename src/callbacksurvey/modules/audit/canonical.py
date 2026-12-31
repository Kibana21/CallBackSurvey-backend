"""Canonical audit record hashing (audit-integrity.md §2): SHA-256 over RFC 8785 JSON."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any

import rfc8785

HASH_VERSION = 1
GENESIS_HASH = "0" * 64


def format_ts(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def record_for_hash(
    *,
    audit_event_id: str,
    organisation_id: str,
    chain_id: str,
    sequence: int,
    occurred_at: datetime,
    actor_type: str,
    actor_ref: str | None,
    action: str,
    entity_type: str | None,
    entity_ref: str | None,
    outcome: str,
    correlation_id: str,
    details: dict[str, Any],
    hash_version: int,
    prev_hash: str,
) -> dict[str, Any]:
    """All hashed fields: every record field except `hash` and `recorded_at`."""
    return {
        "audit_event_id": audit_event_id,
        "organisation_id": organisation_id,
        "chain_id": chain_id,
        "sequence": sequence,
        "occurred_at": format_ts(occurred_at),
        "actor_type": actor_type,
        "actor_ref": actor_ref,
        "action": action,
        "entity_type": entity_type,
        "entity_ref": entity_ref,
        "outcome": outcome,
        "correlation_id": correlation_id,
        "details": details,
        "hash_version": hash_version,
        "prev_hash": prev_hash,
    }


def compute_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(rfc8785.dumps(record)).hexdigest()

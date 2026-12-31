"""Covers AC-F001-016 (verification logic, pure) / TC-F001-016."""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from callbacksurvey.modules.audit.actions import AuditDetailsError, validate_details
from callbacksurvey.modules.audit.canonical import GENESIS_HASH, compute_hash, record_for_hash
from callbacksurvey.modules.audit.verifier import StoredEvent, verify_events

ORG = str(uuid.UUID(int=1))


def _chain(n: int) -> list[StoredEvent]:
    out: list[StoredEvent] = []
    prev = GENESIS_HASH
    t0 = datetime(2026, 12, 31, tzinfo=UTC)
    for i in range(1, n + 1):
        fields = {
            "audit_event_id": str(uuid.UUID(int=1000 + i)),
            "organisation_id": ORG,
            "chain_id": "org:SYNTH_ORG",
            "sequence": i,
            "occurred_at": t0 + timedelta(seconds=i),
            "actor_type": "SYSTEM",
            "actor_ref": "system:test",
            "action": "audit.queried",
            "entity_type": None,
            "entity_ref": None,
            "outcome": "SUCCEEDED",
            "correlation_id": f"c{i}",
            "details": {"limit": i},
            "hash_version": 1,
            "prev_hash": prev,
        }
        h = compute_hash(record_for_hash(**fields))  # type: ignore[arg-type]
        out.append(StoredEvent(**fields, hash=h))  # type: ignore[arg-type]
        prev = h
    return out


def _verify(
    events: list[StoredEvent], n: int, head_hash: str | None = None
) -> tuple[str, int | None, str | None]:
    o = verify_events(
        events,
        from_sequence=1,
        to_sequence=n,
        expected_prev_hash=GENESIS_HASH,
        checkpoints={},
        head_sequence=n,
        head_hash=head_hash or events[-1].hash,
    )
    return o.status, o.first_broken_sequence, o.failure_reason


def test_rfc8785_canonicalisation_is_key_order_independent() -> None:
    a = {"b": 1, "a": [1, "x", None, True], "c": {"z": "é", "y": 2}}
    b = {"c": {"y": 2, "z": "é"}, "a": [1, "x", None, True], "b": 1}
    assert compute_hash(a) == compute_hash(b)
    assert compute_hash(a) != compute_hash({**a, "b": 2})


def test_valid_chain() -> None:
    assert _verify(_chain(10), 10) == ("VALID", None, None)


def test_altered_details_detected() -> None:
    ev = _chain(10)
    ev[4] = dataclasses.replace(ev[4], details={"limit": 999})
    assert _verify(ev, 10) == ("BROKEN", 5, "HASH_MISMATCH")


def test_deleted_record_detected() -> None:
    ev = _chain(10)
    del ev[6]
    assert _verify(ev, 10) == ("BROKEN", 7, "SEQUENCE_GAP")


def test_swapped_prev_hash_detected() -> None:
    ev = _chain(10)
    a, b = ev[2], ev[7]
    ev[2], ev[7] = (
        dataclasses.replace(a, prev_hash=b.prev_hash),
        dataclasses.replace(b, prev_hash=a.prev_hash),
    )
    assert _verify(ev, 10) == ("BROKEN", 3, "PREV_HASH_MISMATCH")


def test_truncated_tail_and_head_mismatch_detected() -> None:
    ev = _chain(10)
    assert _verify(ev[:8], 10) == ("BROKEN", 9, "SEQUENCE_GAP")
    assert _verify(ev, 10, head_hash="f" * 64) == ("BROKEN", 10, "HEAD_MISMATCH")


def test_checkpoint_mismatch_detected() -> None:
    ev = _chain(5)
    o = verify_events(
        ev,
        from_sequence=1,
        to_sequence=5,
        expected_prev_hash=GENESIS_HASH,
        checkpoints={3: "e" * 64},
        head_sequence=5,
        head_hash=ev[-1].hash,
    )
    assert (o.status, o.first_broken_sequence, o.failure_reason) == (
        "BROKEN",
        3,
        "CHECKPOINT_MISMATCH",
    )


@pytest.mark.parametrize(
    "details",
    [
        {"email": "x"},
        {"filters": {"name": "y"}},
        {"filters": {"q": "a@b.example"}},
        {"limit": 1.5},
        {"unknown_key": 1},
    ],
)
def test_details_reject_pii_and_unknown_keys(details: dict[str, object]) -> None:
    with pytest.raises(AuditDetailsError):
        validate_details("audit.queried", details)

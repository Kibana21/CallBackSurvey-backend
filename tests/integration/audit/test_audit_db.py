"""Covers AC-F001-015 / TC-F001-015 and AC-F001-016 / TC-F001-016 (database level)."""

from __future__ import annotations

import asyncio
import statistics
import time

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacksurvey.core.clock import SystemClock
from callbacksurvey.core.db import Database
from callbacksurvey.core.dbtarget import DatabaseTarget, assert_connected_to_target_async
from callbacksurvey.modules.audit.service import verify_chain
from callbacksurvey.modules.audit.writer import AuditEntry, AuditWriter, chain_id_for
from callbacksurvey.modules.organisation.bootstrap import bootstrap_organisation
from tests.support import testdb

pytestmark = pytest.mark.db
CHAIN = chain_id_for("SYNTH_ORG")


def _entry(i: int) -> AuditEntry:
    return AuditEntry(
        action="audit.queried",
        outcome="SUCCEEDED",
        actor_type="SYSTEM",
        actor_ref="system:test",
        details={"limit": i},
    )


async def _setup(engine: AsyncEngine, target: DatabaseTarget) -> tuple[Database, AuditWriter]:
    settings = testdb.test_settings().model_copy(update={"organisation_code": "SYNTH_ORG"})
    db = Database(engine, target)
    org = await bootstrap_organisation(db, settings, "Synthetic organisation")
    return db, AuditWriter(org.id, org.organisation_code, checkpoint_every=100)


async def test_ordinary_mutations_rejected_by_triggers(
    db_engine: AsyncEngine, db_target: DatabaseTarget, committed_cleanup: None
) -> None:
    db, writer = await _setup(db_engine, db_target)
    async with db.unit_of_work() as s:
        ev = await writer.append(s, _entry(1))
    for stmt in (
        "UPDATE audit_events SET details = '{}'::jsonb",
        "DELETE FROM audit_events",
        "TRUNCATE audit_events",
    ):
        async with db_engine.connect() as conn:
            with pytest.raises(DBAPIError) as exc:
                await conn.execute(text(stmt))
            assert "AUDIT_IMMUTABLE" in str(exc.value.orig)
            await conn.rollback()
    async with db_engine.connect() as conn:
        stored = (
            await conn.execute(
                text("SELECT hash FROM audit_events WHERE sequence = :s"), {"s": ev.sequence}
            )
        ).scalar_one()
    assert stored == ev.hash


async def test_concurrent_writers_contiguous_and_valid(
    db_engine: AsyncEngine, db_target: DatabaseTarget, committed_cleanup: None
) -> None:
    db, writer = await _setup(db_engine, db_target)
    latencies: list[float] = []

    async def worker(w: int) -> None:
        for i in range(20):
            start = time.perf_counter()
            async with db.unit_of_work() as s:
                await writer.append(s, _entry(w * 100 + i))
            latencies.append(time.perf_counter() - start)

    await asyncio.gather(*(worker(w) for w in range(50)))
    async with db.session() as s:
        seqs = [
            r[0]
            for r in await s.execute(
                text("SELECT sequence FROM audit_events WHERE chain_id = :c ORDER BY sequence"),
                {"c": CHAIN},
            )
        ]
        result = await verify_chain(s, CHAIN, None, None, SystemClock().now())
    assert seqs == list(range(1, 1002))  # 1 bootstrap event + 1000
    assert result.status == "VALID"
    assert result.latest_checkpoint_sequence == 1000
    q = statistics.quantiles(latencies, n=100)
    print(
        f"\nAUDIT_APPEND_LATENCY p50={statistics.median(latencies) * 1000:.1f}ms "
        f"p95={q[94] * 1000:.1f}ms n={len(latencies)}"
    )


@pytest.mark.parametrize("tamper", ["alter_details", "delete_record", "swap_prev_hash"])
async def test_owner_bypass_tampering_detected(
    tamper: str, db_engine: AsyncEngine, db_target: DatabaseTarget, committed_cleanup: None
) -> None:
    db, writer = await _setup(db_engine, db_target)
    for i in range(10):
        async with db.unit_of_work() as s:
            await writer.append(s, _entry(i))
    # The acknowledged shared-credential bypass (ADR-016), confined to the test database.
    async with db_engine.connect() as conn, conn.begin():
        await assert_connected_to_target_async(conn, db_target)
        await conn.execute(text("ALTER TABLE audit_events DISABLE TRIGGER USER"))
        if tamper == "alter_details":
            await conn.execute(
                text("UPDATE audit_events SET details = '{\"limit\": 99}' WHERE sequence = 5")
            )
        elif tamper == "delete_record":
            await conn.execute(text("DELETE FROM audit_events WHERE sequence = 7"))
        else:
            await conn.execute(
                text(
                    "WITH a AS (SELECT prev_hash FROM audit_events WHERE sequence = 3), "
                    "b AS (SELECT prev_hash FROM audit_events WHERE sequence = 8) "
                    "UPDATE audit_events e SET prev_hash = CASE e.sequence "
                    "WHEN 3 THEN (SELECT prev_hash FROM b) ELSE (SELECT prev_hash FROM a) END "
                    "WHERE e.sequence IN (3, 8)"
                )
            )
        await conn.execute(text("ALTER TABLE audit_events ENABLE TRIGGER USER"))
    async with db.session() as s:
        r = await verify_chain(s, CHAIN, None, None, SystemClock().now())
    expected = {
        "alter_details": (5, "HASH_MISMATCH"),
        "delete_record": (7, "SEQUENCE_GAP"),
        "swap_prev_hash": (3, "PREV_HASH_MISMATCH"),
    }[tamper]
    assert (r.status, r.first_broken_sequence, r.failure_reason) == ("BROKEN", *expected)


async def test_writer_failure_rolls_back_business_change(
    db_engine: AsyncEngine, db_target: DatabaseTarget, committed_cleanup: None
) -> None:
    db, writer = await _setup(db_engine, db_target)
    with pytest.raises(ValueError):  # noqa: PT012 - the whole unit of work must fail
        async with db.unit_of_work() as s:
            await s.execute(
                text(
                    "INSERT INTO principals (id, organisation_id, principal_type, "
                    "external_ref) SELECT gen_random_uuid(), id, 'USER', 'rollback' "
                    "FROM organisations"
                )
            )
            await writer.append(
                s,
                AuditEntry(
                    action="audit.queried", outcome="BOGUS", actor_type="SYSTEM", actor_ref=None
                ),
            )
    async with db_engine.connect() as conn:
        n = (
            await conn.execute(
                text("SELECT count(*) FROM principals WHERE external_ref = 'rollback'")
            )
        ).scalar_one()
    assert n == 0

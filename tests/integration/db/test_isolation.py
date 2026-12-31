"""Covers AC-F001-010 (rollback isolation, serialisation) / TC-F001-010."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from callbacksurvey.core.dbtarget import TEST_SCHEMA
from tests.support import testdb

pytestmark = pytest.mark.db


async def test_connected_to_validated_test_database(db_conn: AsyncConnection) -> None:
    assert (await db_conn.execute(text("SELECT current_schema()"))).scalar_one() == TEST_SCHEMA


async def test_rollback_fixture_leaves_no_residue(db_engine: AsyncEngine) -> None:
    code = "RESIDUE_" + uuid.uuid4().hex[:8].upper()
    async with db_engine.connect() as conn:
        trans = await conn.begin()
        await conn.execute(
            text("INSERT INTO organisations (id, organisation_code, name) VALUES (:i, :c, 'x')"),
            {"i": uuid.uuid4(), "c": code},
        )
        await trans.rollback()
    async with db_engine.connect() as conn:
        n = (
            await conn.execute(
                text("SELECT count(*) FROM organisations WHERE organisation_code = :c"), {"c": code}
            )
        ).scalar_one()
    assert n == 0


async def test_second_run_waits_on_advisory_lock(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as conn:
        got = (
            await conn.execute(
                text("SELECT pg_try_advisory_lock(:k)"), {"k": testdb.ADVISORY_LOCK_KEY}
            )
        ).scalar_one()
    assert got is False  # held by this run's session fixture

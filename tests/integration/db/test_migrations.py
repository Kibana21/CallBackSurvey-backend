"""Covers AC-F001-009 / TC-F001-009 (migration round-trip in schema callbacksurvey_test)."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacksurvey.core.dbtarget import DatabaseTarget
from tests.support import testdb

pytestmark = pytest.mark.db

CP01_TABLES = {
    "organisations",
    "principals",
    "permissions",
    "roles",
    "role_permissions",
    "sod_rules",
    "role_assignments",
    "audit_events",
    "audit_chain_heads",
    "audit_checkpoints",
    "bff_sessions",
}


async def test_round_trip_and_no_drift(db_engine: AsyncEngine, db_target: DatabaseTarget) -> None:
    down = testdb.alembic("downgrade", "base")
    assert down.returncode == 0, down.stderr
    up = testdb.alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    check = testdb.alembic("check")
    assert check.returncode == 0, check.stdout + check.stderr
    async with db_engine.connect() as conn:
        tables = await testdb.existing_tables(conn)
        assert tables >= CP01_TABLES
        triggers = {
            r[0]
            for r in await conn.execute(
                text(
                    "SELECT tgname FROM pg_trigger WHERE tgrelid = 'audit_events'::regclass "
                    "AND NOT tgisinternal AND tgenabled = 'O'"
                )
            )
        }
        assert {"audit_events_no_update_delete", "audit_events_no_truncate"} <= triggers
        await testdb.controlled_cleanup(conn, db_target)


def test_downgrade_refused_for_non_test_database() -> None:
    env = {
        **os.environ,
        "APP_ENV": "local",
        "APP_DATABASE_URL": "postgresql+psycopg://u:p@127.0.0.1:1/Call360_db",
    }
    r = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "-1"],
        cwd=testdb.BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r.returncode != 0
    assert "downgrade is permitted only on the validated callbacksurvey_test schema" in r.stderr

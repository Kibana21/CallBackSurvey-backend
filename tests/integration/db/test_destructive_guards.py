"""ADR-016 / AC-F001-009/010: destructive test operations and downgrades cannot target the
application schema. No test here connects with search_path = callbacksurvey."""

from __future__ import annotations

import dataclasses
import os
import subprocess
import sys

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacksurvey.core.db import build_engine
from callbacksurvey.core.dbtarget import (
    DEV_SCHEMA,
    DatabaseTarget,
    DatabaseTargetError,
    resolve_database_target,
)
from callbacksurvey.core.testdb_ops import controlled_cleanup
from tests.support import testdb

pytestmark = pytest.mark.db


async def test_cleanup_refuses_development_target_before_any_statement(
    db_engine: AsyncEngine, db_target: DatabaseTarget
) -> None:
    dev = resolve_database_target(
        testdb.test_settings().app_database_url.get_secret_value(), test_mode=False
    )
    assert dev.schema == DEV_SCHEMA
    async with db_engine.connect() as conn:  # a test-schema connection; never the dev schema
        with pytest.raises(DatabaseTargetError):
            await controlled_cleanup(conn, dev)
        assert not conn.in_transaction()  # refused before any statement ran


async def test_cleanup_refuses_forged_test_target(
    db_engine: AsyncEngine, db_target: DatabaseTarget
) -> None:
    forged = dataclasses.replace(db_target, schema=DEV_SCHEMA)  # claims is_test, wrong schema
    async with db_engine.connect() as conn:
        with pytest.raises(DatabaseTargetError):
            await controlled_cleanup(conn, forged)
        assert not conn.in_transaction()


async def test_cleanup_verifies_live_schema_not_declared_target(db_target: DatabaseTarget) -> None:
    # Declared target is the test schema, but the live connection's search_path is a
    # harmless system schema: the live identity check must refuse before any DELETE.
    engine = build_engine(db_target, connect_args={"options": "-c search_path=pg_catalog"})
    try:
        async with engine.connect() as conn:
            with pytest.raises(DatabaseTargetError, match="effective schema"):
                await controlled_cleanup(conn, db_target)
    finally:
        await engine.dispose()


def test_downgrade_with_real_local_configuration_is_refused_before_connecting() -> None:
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    env["APP_ENV"] = "local"  # real .env.local (APP_DATABASE_URL) is loaded from the cwd
    r = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "-1"],
        cwd=testdb.BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r.returncode == 2
    assert "downgrade is permitted only on the validated callbacksurvey_test schema" in r.stderr
    assert "Running downgrade" not in r.stderr

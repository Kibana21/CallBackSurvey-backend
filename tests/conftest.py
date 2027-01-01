"""Shared fixtures. Database fixtures fail (never skip) if callbacksurvey_test is unavailable."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from callbacksurvey.core.clock import FakeClock
from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database, build_engine
from callbacksurvey.core.dbtarget import (
    DatabaseTarget,
    DatabaseTargetError,
    assert_connected_to_target_async,
)
from callbacksurvey.main import create_app
from callbacksurvey.modules.configuration.synthetic_seed import seed_cp02
from callbacksurvey.modules.organisation.bootstrap import bootstrap_organisation
from tests.support import testdb, tokens
from tests.support.leakscan import AUDIT_SNAPSHOT_SQL, COLLECTOR, Tee
from tests.support.settings import EPHEMERAL_HMAC, EPHEMERAL_KEK


@pytest.fixture(scope="session", autouse=True)
def _leak_scan_logs() -> None:
    """Route every application log line of the whole run into the leak collector."""
    from callbacksurvey.core.logging import set_default_stream

    set_default_stream(Tee(COLLECTOR.logs))


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    findings = COLLECTOR.scan()
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    line = f"LEAK_SCAN {'FAILED' if findings else 'ok'}: {COLLECTOR.summary()}"
    if reporter is not None:
        reporter.write_line(line)
        for f in findings:
            reporter.write_line(f"  {f}")
    if findings:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


async def _snapshot_audit(conn: AsyncConnection) -> None:
    """Capture audit rows for the leak scan (skipped if the table is absent, e.g. mid-migration)."""
    if "audit_events" not in await testdb.existing_tables(conn):
        return
    rows = await conn.execute(text(AUDIT_SNAPSHOT_SQL))
    COLLECTOR.audit_rows.extend(r[0] for r in rows)


@pytest.fixture(scope="session")
def db_target() -> DatabaseTarget:
    try:
        return testdb.test_target(testdb.test_settings())
    except (testdb.TestDatabaseUnavailableError, DatabaseTargetError) as exc:
        pytest.fail(f"database tests refused: {exc}", pytrace=False)


@pytest.fixture(scope="session")
async def db_engine(db_target: DatabaseTarget) -> AsyncIterator[AsyncEngine]:
    engine = build_engine(db_target, pool_size=10, max_overflow=60)
    try:
        lock_conn = await engine.connect()
    except Exception as exc:
        await engine.dispose()
        pytest.fail(
            f"test database is unavailable ({type(exc).__name__}); database tests fail "
            "rather than skip. Set APP_DATABASE_URL and provision schema callbacksurvey_test.",
            pytrace=False,
        )
    try:
        await assert_connected_to_target_async(lock_conn, db_target)
    except DatabaseTargetError as exc:
        await lock_conn.close()
        await engine.dispose()
        pytest.fail(f"database tests refused: {exc}", pytrace=False)
    from sqlalchemy import text

    # Serialise concurrent test runs against the shared test database.
    # Queue behind any concurrent test run (serialisation), not the 2 s statement lock_timeout.
    await lock_conn.execute(text("SET lock_timeout = '15min'"))
    await lock_conn.execute(text("SET statement_timeout = 0"))
    await lock_conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": testdb.ADVISORY_LOCK_KEY})
    await lock_conn.commit()
    result = testdb.alembic("upgrade", "head")
    if result.returncode != 0:
        pytest.fail(
            "alembic upgrade head failed on schema callbacksurvey_test:\n" + result.stderr[-2000:],
            pytrace=False,
        )
    async with engine.connect() as conn:
        await testdb.controlled_cleanup(conn, db_target)
    try:
        yield engine
    finally:
        async with engine.connect() as conn:
            await testdb.controlled_cleanup(conn, db_target)
        await lock_conn.execute(
            text("SELECT pg_advisory_unlock(:k)"), {"k": testdb.ADVISORY_LOCK_KEY}
        )
        await lock_conn.close()
        await engine.dispose()


@pytest.fixture
async def db_conn(db_engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """Connection inside an outer transaction rolled back after the test (no residue)."""
    async with db_engine.connect() as conn:
        trans = await conn.begin()
        try:
            yield conn
        finally:
            await _snapshot_audit(conn)
            await trans.rollback()


@pytest.fixture
def database(db_conn: AsyncConnection, db_target: DatabaseTarget) -> Database:
    """Database facade in savepoint mode: unit-of-work commits release savepoints only."""
    return Database(db_conn, db_target)


@pytest.fixture
async def committed_cleanup(
    db_engine: AsyncEngine, db_target: DatabaseTarget
) -> AsyncIterator[None]:
    """For tests needing committed data: guarded cleanup after the test."""
    yield
    async with db_engine.connect() as conn:
        await _snapshot_audit(conn)
        await conn.rollback()
        await testdb.controlled_cleanup(conn, db_target)


@pytest.fixture
def api_settings() -> Settings:
    return testdb.test_settings().model_copy(
        update={
            "organisation_code": "SYNTH_ORG",
            "auth_issuer": tokens.ISSUER,
            "auth_audience": tokens.AUDIENCE,
            "auth_staff_clients": [tokens.STAFF_CLIENT],
            "auth_machine_clients": None,  # retired (D-14); the developer's value is ignored
            "context_kek": SecretStr(EPHEMERAL_KEK),
            "dedupe_hmac_key": SecretStr(EPHEMERAL_HMAC),
            "auth_synthetic_enabled": True,
            "rate_limit_per_minute": 10_000,
        }
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def api(
    database: Database, api_settings: Settings, clock: FakeClock
) -> AsyncIterator[httpx.AsyncClient]:
    org = await bootstrap_organisation(database, api_settings, "Synthetic organisation")
    # CP-02 synthetic configuration and sources (SYNTH_SOURCE is bound to tokens.MACHINE_CLIENT).
    await seed_cp02(database, api_settings, org)
    app = create_app(
        api_settings, database=database, token_validator=tokens.validator(), clock=clock
    )

    async def record(response: httpx.Response) -> None:
        await response.aread()
        COLLECTOR.add_response(response.headers, response.text)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://api",
        event_hooks={"response": [record]},
    ) as client:
        client.app = app  # type: ignore[attr-defined]
        yield client

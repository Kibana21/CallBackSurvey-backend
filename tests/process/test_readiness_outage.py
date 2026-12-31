"""Covers AC-F001-013 / TC-F001-013: readiness under DB outage via a TCP proxy."""

from __future__ import annotations

import asyncio
import re
import time

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacksurvey.core.db import Database, build_engine
from callbacksurvey.core.dbtarget import resolve_database_target
from callbacksurvey.main import create_app
from tests.support import testdb
from tests.support.tcp_proxy import TcpProxy

pytestmark = pytest.mark.db
INFRA = re.compile(
    r"(\d{1,3}\.){3}\d{1,3}|localhost|:\d{2,5}\b|postgres|Call360|callbacksurvey_test"
)


async def test_ready_fails_and_recovers(db_engine: AsyncEngine) -> None:
    settings = testdb.test_settings()
    real = testdb.test_target(settings)
    proxy = TcpProxy(real.host, real.port)
    port = await proxy.start()
    dev_url = settings.app_database_url.get_secret_value()
    proxied = dev_url.replace(f":{real.port}/", f":{port}/").replace(
        f"@{real.host}:", "@127.0.0.1:"
    )
    target = resolve_database_target(proxied, test_mode=True)
    db = Database(build_engine(target, pool_size=1, max_overflow=0), target)
    from callbacksurvey.modules.organisation.service import ensure_organisation

    async with db.unit_of_work() as s:
        await ensure_organisation(s, settings.organisation_code, "Synthetic organisation")
    app = create_app(settings, database=db)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        r = await client.get("/health/ready")
        assert r.status_code == 200, r.text
        await proxy.cut()
        start = time.perf_counter()
        r = await client.get("/health/ready")
        assert r.status_code == 503
        assert time.perf_counter() - start <= 2.0
        assert r.json()["checks"]["database"] == "unavailable"
        assert (await client.get("/health/live")).status_code == 200
        assert not INFRA.search(r.text)
        await proxy.restore()
        deadline = time.perf_counter() + 10
        status = 503
        while time.perf_counter() < deadline:
            status = (await client.get("/health/ready")).status_code
            if status == 200:
                break
            await asyncio.sleep(0.25)
        assert status == 200
    await proxy.cut()
    await db.dispose()
    async with db_engine.connect() as conn:
        await testdb.controlled_cleanup(conn, real)

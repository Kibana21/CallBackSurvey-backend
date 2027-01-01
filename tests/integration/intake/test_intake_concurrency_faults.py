"""Covers AC-F002-009 / TC-F002-009 (concurrent duplicates, separate connections, committed data)
and AC-F002-013 / TC-F002-013 (transaction-fault injection: no partial rows, no orphan outbox,
audit chain head unchanged, safe retry)."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacksurvey.core.clock import FakeClock
from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.core.dbtarget import DatabaseTarget
from callbacksurvey.main import create_app
from callbacksurvey.modules.access.synthetic_seed import seed_synthetic
from callbacksurvey.modules.audit.writer import AuditWriter
from callbacksurvey.modules.configuration.synthetic_seed import seed_cp02
from callbacksurvey.modules.intake import faults
from callbacksurvey.modules.organisation.bootstrap import bootstrap_organisation
from tests.support import cp02, tokens
from tests.support.cp02 import insurance, source_a

pytestmark = pytest.mark.db
URL = "/api/v1/callback-requests"


@pytest.fixture
async def committed_api(
    db_engine: AsyncEngine,
    db_target: DatabaseTarget,
    api_settings: Settings,
    committed_cleanup: None,
) -> AsyncIterator[tuple[httpx.AsyncClient, Database]]:
    """App bound to the engine (one connection per request) with committed seed data."""
    database = Database(db_engine, db_target)
    org = await bootstrap_organisation(database, api_settings, "Synthetic organisation")
    await seed_cp02(database, api_settings, org)
    await cp02.register(database, api_settings, "SYNTH_SOURCE_A", cp02.CLIENT_A)
    app = create_app(
        api_settings, database=database, token_validator=tokens.validator(), clock=FakeClock()
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://api"
    ) as client:
        client.app = app  # type: ignore[attr-defined]
        yield client, database


async def test_concurrent_identical_requests(
    committed_api: tuple[httpx.AsyncClient, Database],
) -> None:
    api, database = committed_api
    body = insurance("CONC-1")
    results = await asyncio.gather(
        *[api.post(URL, headers=source_a(), json=body) for _ in range(20)]
    )
    statuses = Counter(r.status_code for r in results)
    assert statuses == {201: 1, 200: 19}, [
        r.text for r in results if r.status_code not in (200, 201)
    ]
    assert len({r.json()["case_id"] for r in results}) == 1
    async with database.session() as s:
        q = text("SELECT count(*) FROM callback_requests WHERE external_reference_id = 'CONC-1'")
        assert await s.scalar(q) == 1
        assert await s.scalar(text("SELECT count(*) FROM callback_cases")) == 1


async def test_concurrent_conflicting_variants(
    committed_api: tuple[httpx.AsyncClient, Database],
) -> None:
    api, database = committed_api
    a = insurance("CONC-2")
    b = insurance("CONC-2")
    b["variables"]["policy"]["premium"]["amount"] = "901.00"
    bodies = [a, b] * 10
    results = await asyncio.gather(*[api.post(URL, headers=source_a(), json=x) for x in bodies])
    created = [i for i, r in enumerate(results) if r.status_code == 201]
    assert len(created) == 1
    winner = bodies[created[0]]
    for body, r in zip(bodies, results, strict=True):
        if r.status_code == 201:
            continue
        expected = 200 if body == winner else 409
        assert r.status_code == expected, r.text
    async with database.session() as s:
        assert await s.scalar(text("SELECT count(*) FROM callback_requests")) == 1


async def _head(database: Database) -> tuple[int, str]:
    async with database.session() as s:
        row = (
            await s.execute(text("SELECT last_sequence, last_hash FROM audit_chain_heads"))
        ).one()
    return int(row[0]), str(row[1])


@pytest.mark.parametrize("point", [*faults.POINTS, "audit_append"])
async def test_fault_injection_leaves_nothing(
    committed_api: tuple[httpx.AsyncClient, Database],
    monkeypatch: pytest.MonkeyPatch,
    point: str,
) -> None:
    api, database = committed_api
    settings = api.app.state.settings  # type: ignore[attr-defined]

    def hook(name: str) -> None:
        if name == point:
            raise RuntimeError(f"injected fault at {name}")

    original = AuditWriter.append

    async def failing_append(self: AuditWriter, session: Any, entry: Any) -> Any:
        if entry.action == "intake.request_accepted":
            raise RuntimeError("injected audit failure")
        return await original(self, session, entry)

    if point == "audit_append":
        monkeypatch.setattr(AuditWriter, "append", failing_append)
    else:
        faults.install(settings, hook)
    try:
        before = await cp02.row_counts(database)
        head = await _head(database)
        r = await api.post(URL, headers=source_a(), json=insurance("FAULT-1"))
        assert r.status_code in (500, 503), r.text
        assert r.json()["code"] in ("INTERNAL_ERROR", "DEPENDENCY_UNAVAILABLE")
        assert await cp02.row_counts(database) == before
        assert await _head(database) == head
        async with database.session() as s:
            orphans = await s.scalar(
                text(
                    "SELECT count(*) FROM outbox_events o "
                    "LEFT JOIN case_events e ON e.event_id = o.event_id WHERE e.event_id IS NULL"
                )
            )
        assert orphans == 0
    finally:
        faults.install(settings, None)
        monkeypatch.undo()
    retry = await api.post(URL, headers=source_a(), json=insurance("FAULT-1"))
    assert retry.status_code == 201
    replay = await api.post(URL, headers=source_a(), json=insurance("FAULT-1"))
    assert replay.status_code == 200


def test_fault_hook_refused_outside_test(api_settings: Settings) -> None:
    local = api_settings.model_copy(update={"app_env": "local"})
    with pytest.raises(faults.FaultHookRefusedError):
        faults.install(local, lambda _name: None)


async def test_concurrent_cancels_single_winner(
    committed_api: tuple[httpx.AsyncClient, Database],
) -> None:
    """AC-F003-009 (race, TC-F003-009): row lock + CAS; exactly one success, nine 409."""
    api, database = committed_api
    settings = api.app.state.settings  # type: ignore[attr-defined]
    await seed_synthetic(database, settings)
    created = await api.post(URL, headers=source_a(), json=insurance("RACE-1"))
    cid = created.json()["case_id"]
    body = {"reason_code": "OTHER", "expected_row_version": 0}
    headers = cp02.staff("ops")
    url = f"/api/v1/callback-cases/{cid}/cancel"
    results = await asyncio.gather(*[api.post(url, headers=headers, json=body) for _ in range(10)])
    assert sorted(r.status_code for r in results) == [200] + [409] * 9
    async with database.session() as s:
        q = text("SELECT count(*) FROM case_events WHERE event_type = 'CASE_STATUS_CHANGED'")
        assert await s.scalar(q) == 1

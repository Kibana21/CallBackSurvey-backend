"""Covers AC-F004-041 (one live version at every instant; duplicate publish), AC-F004-045 (no
lost update), AC-F004-063 (d) (fault inside the audit append) and AC-F004-046 (audit chain
verifies) with separate connections and committed data. The deferred version-reference checks
of migration 0010 fire at these real commits."""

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
from callbacksurvey.modules.organisation.bootstrap import bootstrap_organisation
from tests.support import cp03, tokens
from tests.support.cp02 import staff
from tests.support.cp03 import MKR_A, MKR_B, PV

pytestmark = pytest.mark.db
SFU = "SERVICE_FOLLOW_UP"


@pytest.fixture
async def committed_api(
    db_engine: AsyncEngine,
    db_target: DatabaseTarget,
    api_settings: Settings,
    committed_cleanup: None,
) -> AsyncIterator[tuple[httpx.AsyncClient, Database]]:
    database = Database(db_engine, db_target)
    org = await bootstrap_organisation(database, api_settings, "Synthetic organisation")
    await seed_cp02(database, api_settings, org)
    await seed_synthetic(database, api_settings)
    await cp03.grant(database, api_settings, MKR_B, "SURVEY_MAKER", ("SG",))
    app = create_app(
        api_settings, database=database, token_validator=tokens.validator(), clock=FakeClock()
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://api"
    ) as client:
        client.app = app  # type: ignore[attr-defined]
        yield client, database


async def scalar(database: Database, sql: str, **params: Any) -> Any:
    async with database.session() as s:
        return await s.scalar(text(sql), params)


async def test_concurrent_saves_and_publishes(
    committed_api: tuple[httpx.AsyncClient, Database],
) -> None:
    api, database = committed_api
    draft = await cp03.draft_from_live(api, SFU)
    body = cp03.with_field(draft, "contact_window", cp03.OPTIONAL_FIELD)
    saves = await asyncio.gather(
        *[
            api.put(f"{PV}/{draft['version_id']}", headers=staff(who), json=body)
            for who in (MKR_A, MKR_B, MKR_A, MKR_B)
        ]
    )
    assert Counter(r.status_code for r in saves) == {200: 1, 409: 3}
    assert {r.json()["code"] for r in saves if r.status_code == 409} == {"VERSION_CONFLICT"}
    saved = next(r.json() for r in saves if r.status_code == 200)
    assert saved["row_version"] == draft["row_version"] + 1
    # Only principals whose save succeeded are authors (the creator plus at most one other).
    assert 1 <= len(saved["authors"]) <= 2

    pending = await cp03.submit(api, saved)
    approved = (await cp03.approve(api, pending)).json()
    program_id = approved["program_id"]

    async def observe() -> set[int]:
        seen = set()
        for _ in range(40):
            seen.add(
                int(
                    await scalar(
                        database,
                        "SELECT count(*) FROM program_versions "
                        "WHERE program_id = :p AND state = 'ACTIVE'",
                        p=program_id,
                    )
                )
            )
            await asyncio.sleep(0)
        return seen

    watcher = asyncio.create_task(observe())
    publishes = await asyncio.gather(*[cp03.publish(api, approved) for _ in range(4)])
    seen = await watcher
    assert Counter(r.status_code for r in publishes) == {200: 1, 409: 3}
    assert {r.json()["code"] for r in publishes if r.status_code == 409} <= {
        "VERSION_CONFLICT",
        "INVALID_STATE_TRANSITION",
    }
    assert seen == {1}  # never zero or two live versions
    assert (
        await scalar(
            database, "SELECT count(*) FROM audit_events WHERE action = 'config.version.published'"
        )
        == 2
    )

    # The audit chain still verifies after the whole lifecycle.
    r = await api.post("/api/v1/audit-integrity/verifications", headers=staff("auditor"), json={})
    assert r.status_code in (200, 201), r.text
    assert r.json()["status"] == "VALID", r.text


async def test_fault_inside_the_audit_append_commits_nothing(
    committed_api: tuple[httpx.AsyncClient, Database], monkeypatch: pytest.MonkeyPatch
) -> None:
    api, database = committed_api
    draft = await cp03.draft_from_live(api, SFU)
    command = {
        "expected_row_version": draft["row_version"],
        "change_note": "Fault in audit",
        "acknowledged_warnings": await cp03.acks(api, PV, draft["version_id"]),
    }
    head = await scalar(database, "SELECT last_sequence FROM audit_chain_heads")
    rows = await scalar(database, "SELECT count(*) FROM configuration_lifecycle_events")
    original = AuditWriter.append
    calls = {"n": 0}

    async def failing(self: AuditWriter, session: Any, entry: Any) -> Any:
        if entry.action == "config.version.submitted":
            calls["n"] += 1
            if calls["n"] == 2:  # the second bundle member's audit row
                raise RuntimeError("injected audit fault")
        return await original(self, session, entry)

    monkeypatch.setattr(AuditWriter, "append", failing)
    r = await api.post(f"{PV}/{draft['version_id']}/submit", headers=staff(MKR_A), json=command)
    assert r.status_code == 500
    monkeypatch.setattr(AuditWriter, "append", original)
    assert await scalar(database, "SELECT last_sequence FROM audit_chain_heads") == head
    assert await scalar(database, "SELECT count(*) FROM configuration_lifecycle_events") == rows
    assert await scalar(database, "SELECT count(*) FROM configuration_reviews") == 0
    states = await scalar(
        database,
        "SELECT string_agg(DISTINCT state, ',') FROM program_versions WHERE id = :i",
        i=draft["version_id"],
    )
    assert states == "DRAFT"
    ok = await api.post(f"{PV}/{draft['version_id']}/submit", headers=staff(MKR_A), json=command)
    assert ok.status_code == 200, ok.text
    # Invariant: no frozen version carries a validation report with an error (AC-F004-063).
    bad = await scalar(
        database,
        "SELECT count(*) FROM configuration_reviews "
        "WHERE (evidence->'validation_report'->>'error_count')::int > 0",
    )
    assert bad == 0

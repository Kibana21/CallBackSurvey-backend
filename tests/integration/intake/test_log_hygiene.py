"""Covers AC-F002-018 / TC-F002-018 (log part): external references and context values never
appear in application log lines (access log records route templates only, not query strings)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from callbacksurvey.core.db import Database
from tests.support import cp02
from tests.support.cp02 import SENTINEL, insurance, source_a, staff
from tests.support.leakscan import COLLECTOR

pytestmark = pytest.mark.db


@pytest.fixture
async def world(api: httpx.AsyncClient, database: Database) -> dict[str, Any]:
    return await cp02.cp02_world(api, database)


async def test_no_reference_or_context_in_logs(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    start = len(COLLECTOR.logs.getvalue())
    ref = "LOGCHECK-REF-7731"
    body = insurance(ref)
    body["variables"]["customer"]["name"] = SENTINEL
    r = await api.post("/api/v1/callback-requests", headers=source_a(), json=body)
    assert r.status_code == 201
    await api.post("/api/v1/callback-requests", headers=source_a(), json=body)  # replay
    conflict = insurance(ref)
    await api.post("/api/v1/callback-requests", headers=source_a(), json=conflict)
    await api.get(
        "/api/v1/callback-cases", headers=staff("supervisor"), params={"external_reference_id": ref}
    )
    logs = COLLECTOR.logs.getvalue()[start:]
    assert logs  # requests were logged
    for value in (ref, SENTINEL, "SYN-POL-0001", "+6580000001", "800.00"):
        assert value not in logs

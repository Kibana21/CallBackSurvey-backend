"""Covers AC-F001-016 (API), AC-F001-017, AC-F001-019 (audit), AC-F001-020, AC-F001-014 (audit)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.clock import FakeClock
from callbacksurvey.core.db import Database
from callbacksurvey.modules.access.synthetic_seed import seed_synthetic
from callbacksurvey.modules.audit.writer import AuditEntry, AuditWriter
from tests.support import tokens

pytestmark = pytest.mark.db
AUDITOR = {"Authorization": f"Bearer {tokens.mint('synthetic:auditor')}"}
ADMIN = {"Authorization": f"Bearer {tokens.mint('synthetic:platform-admin')}"}


@pytest.fixture
async def seeded(api: httpx.AsyncClient, database: Database) -> httpx.AsyncClient:
    await seed_synthetic(database, api.app.state.settings)  # type: ignore[attr-defined]
    return api


async def test_search_is_audited_first_and_admin_denied(
    seeded: httpx.AsyncClient, database: Database
) -> None:
    r = await seeded.get(
        "/api/v1/audit-events",
        headers={**AUDITOR, "X-Correlation-ID": "corr-1"},
        params={"action": "access.role_assignment.created"},
    )
    assert r.status_code == 200
    async with database.session() as s:
        q = (
            await s.execute(
                text(
                    "SELECT correlation_id, details FROM audit_events WHERE action = "
                    "'audit.queried' ORDER BY sequence DESC LIMIT 1"
                )
            )
        ).one()
    assert q[0] == "corr-1"
    assert "items" not in q[1]
    assert (await seeded.get("/api/v1/audit-events", headers=ADMIN)).status_code == 403


async def test_search_fails_closed_when_audit_write_fails(
    seeded: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(self: AuditWriter, session: Any, entry: AuditEntry) -> Any:
        if entry.action == "audit.queried":
            raise RuntimeError("audit store down")
        return await original(self, session, entry)

    original = AuditWriter.append
    monkeypatch.setattr(AuditWriter, "append", boom)
    r = await seeded.get("/api/v1/audit-events", headers=AUDITOR)
    assert r.status_code == 503
    assert r.json()["code"] == "DEPENDENCY_UNAVAILABLE"
    assert "items" not in r.json()


async def test_pagination_stable_with_concurrent_inserts(
    seeded: httpx.AsyncClient, database: Database
) -> None:
    org = seeded.app.state  # type: ignore[attr-defined]
    del org
    from callbacksurvey.api.deps import get_org  # noqa: F401

    async with database.session() as s:
        (org_id,) = (await s.execute(text("SELECT id FROM organisations"))).one()
    writer = AuditWriter(org_id, "SYNTH_ORG")
    for i in range(250):
        async with database.unit_of_work() as s:
            await writer.append(
                s,
                AuditEntry(
                    "audit.queried", "SUCCEEDED", "SYSTEM", "system:t", details={"limit": i}
                ),
            )
    async with database.session() as s:
        existing = {r[0] for r in await s.execute(text("SELECT sequence FROM audit_events"))}
    seen: list[int] = []
    cursor = None
    inserted = 0
    while True:
        params: dict[str, Any] = {"limit": 25, **({"cursor": cursor} if cursor else {})}
        page = (await seeded.get("/api/v1/audit-events", headers=AUDITOR, params=params)).json()
        seen += [i["sequence"] for i in page["items"]]
        if inserted < 20:
            async with database.unit_of_work() as s:
                await writer.append(
                    s,
                    AuditEntry(
                        "audit.queried", "SUCCEEDED", "SYSTEM", "system:t", details={"limit": 1}
                    ),
                )
            inserted += 1
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen))  # no duplicates
    assert existing <= set(seen)  # no omissions of rows present at start
    for bad in (0, 101):
        assert (
            await seeded.get("/api/v1/audit-events", headers=AUDITOR, params={"limit": bad})
        ).status_code == 422


async def test_verification_endpoint_valid(seeded: httpx.AsyncClient) -> None:
    r = await seeded.post("/api/v1/audit-integrity/verifications", headers=AUDITOR, json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "VALID"
    assert body["latest_checkpoint_anchored"] is False
    too_big = await seeded.post(
        "/api/v1/audit-integrity/verifications",
        headers=AUDITOR,
        json={"from_sequence": 1, "to_sequence": 200_000},
    )
    assert too_big.status_code in (200, 422)


async def test_rate_limit_429_with_retry_after(seeded: httpx.AsyncClient, clock: FakeClock) -> None:
    app = seeded.app  # type: ignore[attr-defined]
    from callbacksurvey.core.ratelimit import RateLimiter

    app.state.rate_limiter = RateLimiter(5, clock)
    statuses = [(await seeded.get("/api/v1/me", headers=AUDITOR)).status_code for _ in range(6)]
    assert statuses[:5] == [200] * 5
    last = await seeded.get("/api/v1/me", headers=AUDITOR)
    assert last.status_code == 429
    retry = int(last.headers["Retry-After"])
    assert retry >= 1
    clock.advance(retry)
    assert (await seeded.get("/api/v1/me", headers=AUDITOR)).status_code == 200

"""AC-F001-012 / TC-F001-012: inject the sentinel through every input path; the session-end
leak scan (tests/conftest.py) then asserts it never reaches logs, responses or audit details."""

from __future__ import annotations

import httpx
import pytest
from fastapi import APIRouter

from callbacksurvey.core.db import Database
from callbacksurvey.modules.access.synthetic_seed import seed_synthetic
from tests.support import tokens
from tests.support.leakscan import COLLECTOR, SENTINEL

pytestmark = pytest.mark.db


async def test_sentinel_injected_across_inputs(api: httpx.AsyncClient, database: Database) -> None:
    await seed_synthetic(database, api.app.state.settings)  # type: ignore[attr-defined]
    admin = {"Authorization": f"Bearer {tokens.mint('synthetic:platform-admin')}"}
    sentinel_claims = tokens.mint(
        "synthetic:sentinel",
        name="Synthetic Sentinel",
        groups=[f"group-{SENTINEL}"],
        extra={"email": f"{SENTINEL}@example.invalid"},
    )

    router = APIRouter()

    @router.get("/api/v1/_test/explode")
    async def explode() -> None:
        raise RuntimeError(f"boom {SENTINEL} postgresql+psycopg://u:{SENTINEL}@localhost/x")

    api.app.include_router(router)  # type: ignore[attr-defined]
    before = len(COLLECTOR.responses)
    probes = [
        api.get("/api/v1/me", headers={"Authorization": f"Bearer {SENTINEL}"}),
        api.get("/api/v1/me", headers={"Authorization": f"Bearer {SENTINEL}.{SENTINEL}.x"}),
        api.get("/api/v1/access/roles", headers={"Authorization": f"Bearer {sentinel_claims}"}),
        api.get(
            "/api/v1/me",
            headers={
                "Authorization": f"Bearer {sentinel_claims}",
                "X-Correlation-ID": f"{SENTINEL} with space",
            },
        ),
        api.post(
            "/api/v1/access/role-assignments",
            headers=admin,
            json={"unexpected": SENTINEL, "reason": SENTINEL},
        ),
        api.get("/api/v1/audit-events", headers=admin, params={"action": SENTINEL}),
        api.get("/api/v1/access/role-assignments", headers=admin, params={"cursor": SENTINEL}),
        api.get("/api/v1/_test/explode", headers=admin),
    ]
    statuses = [(await p).status_code for p in probes]
    assert statuses == [401, 401, 403, 200, 422, 403, 422, 500]
    # Responses for these probes are in the collector; none may contain the sentinel.
    assert all(SENTINEL not in r for r in COLLECTOR.responses[before:])

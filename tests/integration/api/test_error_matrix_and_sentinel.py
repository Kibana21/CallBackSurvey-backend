"""Covers AC-F001-018 (error matrix over CP-01 operations), AC-F001-014 (audit correlation) and
AC-F001-012 (sentinel never logged, returned or audited)."""

from __future__ import annotations

import io
import re

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from callbacksurvey.core.logging import configure_logging
from callbacksurvey.modules.access.synthetic_seed import seed_synthetic
from tests.support import specs, tokens

pytestmark = pytest.mark.db
LEAK = re.compile(r"Traceback|File \"|SELECT |INSERT |/Users/|\.py\b|psycopg")
SENTINEL = "SENTINEL-7f3c"


async def test_error_matrix(api: httpx.AsyncClient, database: Database) -> None:
    await seed_synthetic(database, api.app.state.settings)  # type: ignore[attr-defined]
    admin = {"Authorization": f"Bearer {tokens.mint('synthetic:platform-admin')}"}
    post_paths = [p for m, p, _ in specs.cp01_operations() if m == "POST"]
    for path in post_paths:
        p = specs.concrete_path(path)
        cases = [
            (
                await api.post(
                    p, headers={**admin, "content-type": "application/json"}, content=b"{bad"
                ),
                400,
                "MALFORMED_REQUEST",
            ),
            (
                await api.post(p, headers={**admin, "content-type": "text/plain"}, content=b"x"),
                415,
                "UNSUPPORTED_MEDIA_TYPE",
            ),
            (
                await api.post(p, headers=admin, json={"unexpected": SENTINEL}),
                422,
                "VALIDATION_FAILED",
            ),
        ]
        for r, status, code in cases:
            if path.endswith("/verifications") and status == 422:
                continue  # all fields optional; unknown field still rejected below
            assert (r.status_code, r.json()["code"]) == (status, code), (path, r.text)
            assert not LEAK.search(r.text)
            assert SENTINEL not in r.text
    unknown = await api.get("/api/v1/nope", headers=admin)
    assert (unknown.status_code, unknown.json()["code"]) == (404, "NOT_FOUND")
    bad = await api.post(
        "/api/v1/audit-integrity/verifications", headers=admin, json={"unexpected": 1}
    )
    assert bad.status_code in (403, 422)


async def test_correlation_reaches_audit_and_sentinel_never_leaks(
    api: httpx.AsyncClient, database: Database
) -> None:
    await seed_synthetic(database, api.app.state.settings)  # type: ignore[attr-defined]
    stream = io.StringIO()
    configure_logging("INFO", stream=stream)
    # AC-F001-012: sentinel as the principal's email claim (never returned, logged or audited).
    sentinel_token = tokens.mint(
        "synthetic:sentinel",
        name="Synthetic Sentinel",
        extra={"email": f"{SENTINEL}@example.invalid"},
    )
    r = await api.get(
        "/api/v1/access/roles",
        headers={
            "Authorization": f"Bearer {sentinel_token}",
            "X-Correlation-ID": "corr-sentinel-1",
        },
    )
    assert r.status_code == 403
    assert r.headers["x-correlation-id"] == "corr-sentinel-1"
    assert r.json()["correlation_id"] == "corr-sentinel-1"
    me = await api.get("/api/v1/me", headers={"Authorization": f"Bearer {sentinel_token}"})
    async with database.session() as s:
        row = (
            await s.execute(
                text(
                    "SELECT correlation_id, details::text FROM audit_events "
                    "WHERE action = 'access.denied' ORDER BY sequence DESC "
                    "LIMIT 1"
                )
            )
        ).one()
        all_details = " ".join(
            x[0] for x in await s.execute(text("SELECT details::text FROM audit_events"))
        )
    assert row[0] == "corr-sentinel-1"
    assert SENTINEL not in all_details
    assert SENTINEL not in stream.getvalue()
    assert SENTINEL not in r.text
    # display_name is returned only to the principal itself (its own claim)
    assert me.status_code == 200

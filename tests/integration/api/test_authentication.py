"""Covers AC-F001-001/TC-F001-001 and AC-F001-004/TC-F001-004 over CP-01 staff operations."""

from __future__ import annotations

import httpx
import pytest

from tests.support import specs, tokens

pytestmark = pytest.mark.db
STAFF_OPS = specs.staff_operations()


@pytest.mark.parametrize(("method", "path"), [(m, p) for m, p, _ in STAFF_OPS])
@pytest.mark.parametrize("variant", sorted(tokens.invalid_variants()))
async def test_invalid_tokens_get_401(
    api: httpx.AsyncClient, method: str, path: str, variant: str
) -> None:
    raw = tokens.invalid_variants()[variant]
    headers = {"Authorization": f"Bearer {raw}"} if raw else {}
    r = await api.request(
        method, specs.concrete_path(path), headers=headers, json={} if method == "POST" else None
    )
    assert r.status_code == 401, r.text
    body = r.json()
    assert body["code"] == "AUTH_REQUIRED"
    assert set(body) <= {"type", "title", "status", "code", "correlation_id", "detail"}


@pytest.mark.parametrize(("method", "path"), [(m, p) for m, p, _ in STAFF_OPS])
async def test_machine_credentials_refused(api: httpx.AsyncClient, method: str, path: str) -> None:
    mapped = await api.request(
        method,
        specs.concrete_path(path),
        headers={"Authorization": f"Bearer {tokens.machine_token()}"},
        json={} if method == "POST" else None,
    )
    assert mapped.status_code == 403
    assert mapped.json()["code"] == "CREDENTIAL_TYPE_NOT_PERMITTED"
    unmapped = await api.request(
        method,
        specs.concrete_path(path),
        headers={"Authorization": f"Bearer {tokens.machine_token('unmapped-client')}"},
        json={} if method == "POST" else None,
    )
    assert unmapped.status_code == 401
    assert unmapped.json()["code"] == "AUTH_REQUIRED"

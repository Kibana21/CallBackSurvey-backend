"""Covers AC-F002-017 / TC-F002-017 (source registry administration) and AC-F001-004 with
registry-bound machine identities (access-control-model.md §8)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from tests.support import cp02, tokens
from tests.support.cp02 import insurance, staff

pytestmark = pytest.mark.db
URL = "/api/v1/sources"


@pytest.fixture
async def world(api: httpx.AsyncClient, database: Database) -> dict[str, Any]:
    return await cp02.cp02_world(api, database)


def _create(code: str, client: str | None, *, synthetic: bool = True) -> dict[str, Any]:
    return {
        "source_code": code,
        "source_type": "API" if client else "MANUAL",
        "is_synthetic": synthetic,
        "identity_binding": {"issuer": tokens.ISSUER, "client_id": client} if client else None,
        "program_grants": [{"program_code": "POST_SALE_VERIFICATION", "market_code": "SG"}],
        "reason_code": "ONBOARDING",
    }


async def _audits(database: Database, action: str) -> int:
    async with database.session() as s:
        q = text("SELECT count(*) FROM audit_events WHERE action = :a")
        return int(await s.scalar(q, {"a": action}) or 0)


async def test_register_change_disable_enable(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    admin = staff("platform-admin")
    r = await api.post(URL, headers=admin, json=_create("SYNTH_NEW", "synth-client-new"))
    assert r.status_code == 201, r.text
    src = r.json()
    assert src["active"] is True
    assert src["row_version"] == 0
    assert await _audits(database, "source.registered") >= 1
    grants = await api.post(
        f"{URL}/{src['source_id']}/program-grants",
        headers=admin,
        json={
            "program_grants": [
                {"program_code": "POST_SALE_VERIFICATION", "market_code": "SG"},
                {"program_code": "SERVICE_FOLLOW_UP", "market_code": "SG"},
            ],
            "reason_code": "CONFIGURATION_CHANGE",
            "expected_row_version": 0,
        },
    )
    assert grants.status_code == 200
    assert len(grants.json()["program_grants"]) == 2
    assert await _audits(database, "source.program_grants_changed") == 1
    new_token = cp02.auth(tokens.machine_token("synth-client-new"))
    ok = await api.post("/api/v1/callback-requests", headers=new_token, json=insurance("NEW-1"))
    assert ok.status_code == 201
    off = await api.post(
        f"{URL}/{src['source_id']}/status",
        headers=admin,
        json={"active": False, "reason_code": "OFFBOARDING", "expected_row_version": 1},
    )
    assert off.status_code == 200
    assert off.json()["active"] is False
    denied = await api.post("/api/v1/callback-requests", headers=new_token, json=insurance("NEW-2"))
    assert (denied.status_code, denied.json()["code"]) == (403, "SOURCE_INACTIVE")
    stale = await api.post(
        f"{URL}/{src['source_id']}/status",
        headers=admin,
        json={"active": True, "reason_code": "ONBOARDING", "expected_row_version": 1},
    )
    assert (stale.status_code, stale.json()["code"]) == (409, "VERSION_CONFLICT")
    on = await api.post(
        f"{URL}/{src['source_id']}/status",
        headers=admin,
        json={"active": True, "reason_code": "ONBOARDING", "expected_row_version": 2},
    )
    assert on.status_code == 200
    assert await _audits(database, "source.status_changed") == 2


async def test_registration_conflicts_and_rules(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    admin = staff("platform-admin")
    dup = await api.post(URL, headers=admin, json=_create("SYNTH_SOURCE_A", "another-client"))
    assert (dup.status_code, dup.json()["code"]) == (409, "DUPLICATE_SOURCE")
    binding = await api.post(URL, headers=admin, json=_create("SYNTH_X", cp02.CLIENT_A))
    assert (binding.status_code, binding.json()["code"]) == (409, "IDENTITY_BINDING_CONFLICT")
    staff_client = await api.post(URL, headers=admin, json=_create("SYNTH_Y", tokens.STAFF_CLIENT))
    assert (staff_client.status_code, staff_client.json()["code"]) == (
        409,
        "IDENTITY_BINDING_CONFLICT",
    )
    real = await api.post(
        URL, headers=admin, json=_create("REAL_Z", "real-client", synthetic=False)
    )
    assert real.status_code == 422
    assert real.json()["errors"] == [
        {"pointer": "/is_synthetic", "code": "real_traffic_not_authorised"}
    ]
    unknown = _create("SYNTH_W", "w-client")
    unknown["program_grants"] = [{"program_code": "NOT_A_PROGRAM", "market_code": "SG"}]
    r = await api.post(URL, headers=admin, json=unknown)
    assert r.status_code == 422
    assert r.json()["errors"] == [{"pointer": "/program_grants/0", "code": "unknown_program"}]
    manual_with_binding = _create("SYNTH_M", "m-client") | {"source_type": "MANUAL"}
    r = await api.post(URL, headers=admin, json=manual_with_binding)
    assert r.json()["errors"] == [{"pointer": "/identity_binding", "code": "binding_not_allowed"}]


async def test_registry_permissions(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    ops = staff("ops")
    listed = await api.get(URL, headers=ops)
    assert listed.status_code == 200
    codes = {s["source_code"] for s in listed.json()["items"]}
    assert {"SYNTH_SOURCE", "SYNTH_MANUAL", "SYNTH_SOURCE_A"} <= codes
    one = listed.json()["items"][0]
    assert (await api.get(f"{URL}/{one['source_id']}", headers=ops)).status_code == 200
    change = await api.post(URL, headers=ops, json=_create("SYNTH_OPS", "ops-client"))
    assert (change.status_code, change.json()["code"]) == (403, "PERMISSION_DENIED")
    assert (await api.get(URL, headers=staff("reviewer"))).status_code == 403
    machine = await api.get(URL, headers=cp02.source_a())
    assert (machine.status_code, machine.json()["code"]) == (403, "CREDENTIAL_TYPE_NOT_PERMITTED")
    page = await api.get(URL, headers=staff("platform-admin"), params={"limit": 2})
    assert len(page.json()["items"]) == 2
    nxt = await api.get(
        URL,
        headers=staff("platform-admin"),
        params={"limit": 2, "cursor": page.json()["next_cursor"]},
    )
    first = {s["source_code"] for s in page.json()["items"]}
    second = {s["source_code"] for s in nxt.json()["items"]}
    assert not first & second


async def test_source_scope_limits_visibility(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """OPS with a source-scoped assignment sees only those sources (S level)."""
    admin = staff("platform-admin")
    r = await api.post(
        "/api/v1/access/role-assignments",
        headers=admin,
        json={
            "principal_type": "USER",
            "principal_ref": "synthetic:ops-a",
            "role_code": "OPERATIONS_OFFICER",
            "scope": {
                "organisation_code": "SYNTH_ORG",
                "market_codes": ["SG"],
                "program_codes": None,
                "source_codes": ["SYNTH_SOURCE_A"],
            },
            "reason": "scope test",
            "expires_at": None,
        },
    )
    assert r.status_code == 201
    listed = await api.get(URL, headers=staff("ops-a"))
    assert {s["source_code"] for s in listed.json()["items"]} == {"SYNTH_SOURCE_A"}
    other = world["B"]
    assert (await api.get(f"{URL}/{other.id}", headers=staff("ops-a"))).status_code == 404

"""Covers AC-F001-002, 003, 005 (DB leg), 006, 007, 008, 019 (assignments)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from callbacksurvey.modules.access import catalogue_amendments, seed_v1
from callbacksurvey.modules.access.synthetic_seed import seed_synthetic
from tests.support import specs, tokens

pytestmark = pytest.mark.db
ORG_SCOPE: dict[str, Any] = {
    "organisation_code": "SYNTH_ORG",
    "market_codes": None,
    "program_codes": None,
    "source_codes": None,
}


def h(sub: str, groups: list[str] | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens.mint(sub, groups=groups)}"}


ADMIN, AUDITOR, NOBODY = (
    h("synthetic:platform-admin"),
    h("synthetic:auditor"),
    h("synthetic:no-roles"),
)


@pytest.fixture
async def seeded(api: httpx.AsyncClient, database: Database) -> httpx.AsyncClient:
    await seed_synthetic(database, api.app.state.settings)  # type: ignore[attr-defined]
    return api


async def _count(database: Database, sql: str, **params: str) -> int:
    async with database.session() as s:
        return int((await s.execute(text(sql), params)).scalar_one())


def _grant(ref: str, role: str, ptype: str = "USER", **scope: Any) -> dict[str, Any]:
    return {
        "principal_type": ptype,
        "principal_ref": ref,
        "role_code": role,
        "scope": {**ORG_SCOPE, **scope},
        "reason": "test grant",
        "expires_at": None,
    }


async def test_denials_are_403_and_audited(seeded: httpx.AsyncClient, database: Database) -> None:
    for method, path, op in specs.cp01_operations():
        if not op.get("x-permissions"):
            continue
        before = await _count(
            database, "SELECT count(*) FROM audit_events WHERE action = 'access.denied'"
        )
        r = await seeded.request(
            method, specs.concrete_path(path), headers=NOBODY, json={} if method == "POST" else None
        )
        assert r.status_code == 403, (path, r.text)
        assert r.json()["code"] == "PERMISSION_DENIED"
        after = await _count(
            database, "SELECT count(*) FROM audit_events WHERE action = 'access.denied'"
        )
        assert after == before + 1


async def test_catalogue_db_matches_seed(seeded: httpx.AsyncClient) -> None:
    roles = (await seeded.get("/api/v1/access/roles", headers=ADMIN)).json()
    got = {
        (r["code"], g["permission"], g["scope_level"], g["staging_only"])
        for r in roles["roles"]
        for g in r["grants"]
    }
    assert got == set(seed_v1.ROLE_PERMISSIONS)
    perms = (await seeded.get("/api/v1/access/permissions", headers=AUDITOR)).json()["items"]
    assert len(perms) == 37
    # The database holds the catalogue as it stands: v1 with its amendments (migration 0014).
    assert {(p["code"], p["description"], p["enforced_from_checkpoint"]) for p in perms} == set(
        catalogue_amendments.permissions()
    )
    call_test = next(p for p in perms if p["code"] == "call.test")
    assert call_test["description"].startswith("Start or stop authorised synthetic test conv")
    assert call_test["enforced_from_checkpoint"] == "CP-04"
    assert [s["id"] for s in roles["sod_rules"]] == ["SOD-001", "SOD-002", "SOD-003", "SOD-004"]


async def test_me_for_fixture_principals(seeded: httpx.AsyncClient) -> None:
    admin = (await seeded.get("/api/v1/me", headers=ADMIN)).json()
    assert {p["permission"] for p in admin["effective_permissions"]} >= {"access.admin"}
    assert "audit.read" not in {p["permission"] for p in admin["effective_permissions"]}
    group = (
        await seeded.get("/api/v1/me", headers=h("synthetic:group-auditor", ["synthetic-auditors"]))
    ).json()
    assert "audit.read" in {p["permission"] for p in group["effective_permissions"]}
    nobody = (await seeded.get("/api/v1/me", headers=NOBODY)).json()
    assert nobody["effective_permissions"] == []
    assert set(admin) == {
        "principal_id",
        "principal_type",
        "organisation_code",
        "display_name",
        "auth_mode",
        "role_assignments",
        "effective_permissions",
    }


async def test_create_assignment_scenarios(seeded: httpx.AsyncClient, database: Database) -> None:
    rows = "SELECT count(*) FROM role_assignments"
    n0 = await _count(database, rows)
    ok = await seeded.post(
        "/api/v1/access/role-assignments",
        headers=ADMIN,
        json=_grant("synthetic:new-ops", "OPERATIONS_OFFICER", market_codes=["SG"]),
    )
    assert ok.status_code == 201, ok.text
    n1 = await _count(database, rows)
    assert n1 == n0 + 1
    created = await _count(
        database,
        "SELECT count(*) FROM audit_events WHERE action = "
        "'access.role_assignment.created' AND entity_ref = :ref",
        ref=ok.json()["assignment_id"],
    )
    assert created == 1
    self_grant = await seeded.post(
        "/api/v1/access/role-assignments",
        headers=ADMIN,
        json=_grant("synthetic:platform-admin", "AUDITOR"),
    )
    assert (self_grant.status_code, self_grant.json()["code"]) == (403, "SELF_ASSIGNMENT_FORBIDDEN")
    maker_checker = await seeded.post(
        "/api/v1/access/role-assignments",
        headers=ADMIN,
        json=_grant("synthetic:maker", "SURVEY_CHECKER", market_codes=["SG"]),
    )
    assert (maker_checker.status_code, maker_checker.json()["code"]) == (409, "SOD_CONFLICT")
    admin_reviewer = await seeded.post(
        "/api/v1/access/role-assignments",
        headers=ADMIN,
        json=_grant("synthetic:supervisor", "PLATFORM_ADMIN"),
    )
    assert (admin_reviewer.status_code, admin_reviewer.json()["code"]) == (409, "SOD_CONFLICT")
    assert await _count(database, rows) == n1
    rejected = await _count(
        database, "SELECT count(*) FROM audit_events WHERE action = 'access.sod_violation_rejected'"
    )
    assert rejected == 2
    dup = await seeded.post(
        "/api/v1/access/role-assignments",
        headers=ADMIN,
        json=_grant("synthetic:new-ops", "OPERATIONS_OFFICER", market_codes=["SG"]),
    )
    assert (dup.status_code, dup.json()["code"]) == (409, "DUPLICATE_ASSIGNMENT")
    wrong_org = await seeded.post(
        "/api/v1/access/role-assignments",
        headers=ADMIN,
        json=_grant("x", "AUDITOR", organisation_code="OTHER_ORG"),
    )
    assert wrong_org.status_code == 422


async def test_revoke_scenarios(seeded: httpx.AsyncClient) -> None:
    ok = (
        await seeded.post(
            "/api/v1/access/role-assignments",
            headers=ADMIN,
            json=_grant("synthetic:temp-auditor", "AUDITOR"),
        )
    ).json()
    temp = h("synthetic:temp-auditor")
    assert (await seeded.get("/api/v1/audit-events", headers=temp)).status_code == 200
    url = f"/api/v1/access/role-assignments/{ok['assignment_id']}/revoke"
    stale = await seeded.post(url, headers=ADMIN, json={"reason": "r", "expected_row_version": 9})
    assert (stale.status_code, stale.json()["code"]) == (409, "VERSION_CONFLICT")
    rv = await seeded.post(url, headers=ADMIN, json={"reason": "r", "expected_row_version": 0})
    assert rv.status_code == 200
    assert rv.json()["status"] == "REVOKED"
    assert (await seeded.get("/api/v1/audit-events", headers=temp)).status_code == 403
    again = await seeded.post(url, headers=ADMIN, json={"reason": "r", "expected_row_version": 1})
    assert (again.status_code, again.json()["code"]) == (409, "ALREADY_REVOKED")
    missing = await seeded.get(
        "/api/v1/access/role-assignments/00000000-0000-4000-8000-000000000999", headers=ADMIN
    )
    assert missing.status_code == 404


async def test_concurrent_maker_and_checker_grants_one_wins(
    db_engine: Any, db_target: Any, api_settings: Any, clock: Any, committed_cleanup: None
) -> None:
    """Real concurrency: separate pooled connections (not the shared savepoint connection)."""
    from callbacksurvey.main import create_app

    db = Database(db_engine, db_target)
    await seed_synthetic(db, api_settings)
    app = create_app(api_settings, database=db, token_validator=tokens.validator(), clock=clock)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as c:
        ref = "synthetic:race-subject"
        results = await asyncio.gather(
            c.post(
                "/api/v1/access/role-assignments",
                headers=ADMIN,
                json=_grant(ref, "SURVEY_MAKER", market_codes=["SG"]),
            ),
            c.post(
                "/api/v1/access/role-assignments",
                headers=ADMIN,
                json=_grant(ref, "SURVEY_CHECKER", market_codes=["SG"]),
            ),
        )
    assert sorted(r.status_code for r in results) == [201, 409]


async def test_assignment_pagination_and_limits(seeded: httpx.AsyncClient) -> None:
    for i in range(30):
        r = await seeded.post(
            "/api/v1/access/role-assignments",
            headers=ADMIN,
            json=_grant(f"synthetic:page-{i}", "OPERATIONS_OFFICER"),
        )
        assert r.status_code == 201
    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 7, **({"cursor": cursor} if cursor else {})}
        page = (
            await seeded.get("/api/v1/access/role-assignments", headers=ADMIN, params=params)
        ).json()
        seen += [i["assignment_id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) >= 30
    for bad in (0, 101):
        r = await seeded.get(
            "/api/v1/access/role-assignments", headers=ADMIN, params={"limit": bad}
        )
        assert r.status_code == 422

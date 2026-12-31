"""Contract conformance (CP-01 gate): implemented routes == specs CP-01 operations, and responses
validate against the specs' response schemas. Covers AC-F001-006/018 and the CP-01 contract gate."""

from __future__ import annotations

from typing import Any

import httpx
import jsonschema
import pytest

from callbacksurvey.core.db import Database
from callbacksurvey.main import create_app
from callbacksurvey.modules.access.synthetic_seed import seed_synthetic
from tests.support import specs, tokens
from tests.support.settings import make_settings

pytestmark = pytest.mark.db


def test_route_inventory_matches_contract() -> None:
    app = create_app(make_settings())
    implemented = {(m.upper(), p) for p, item in app.openapi()["paths"].items() for m in item}
    contract = {(m, p) for m, p, _ in specs.cp01_operations()}
    assert implemented == contract
    for _m, _p, op in specs.cp01_operations():
        assert "x-permissions" in op


def _schema_for(op: dict[str, Any], status: int) -> dict[str, Any] | None:
    resp = op["responses"].get(str(status))
    if resp is None:
        return None
    if "$ref" in resp:
        resp = specs.openapi()["components"]["responses"][resp["$ref"].split("/")[-1]]
    content = resp.get("content", {})
    media = content.get("application/json") or content.get("application/problem+json")
    return media["schema"] if media else None


def _validate(instance: Any, schema: dict[str, Any]) -> None:
    full = {"components": specs.openapi()["components"], **schema}
    jsonschema.Draft202012Validator(full, format_checker=jsonschema.FormatChecker()).validate(
        instance
    )


async def test_responses_validate_against_contract(
    api: httpx.AsyncClient, database: Database
) -> None:
    await seed_synthetic(database, api.app.state.settings)  # type: ignore[attr-defined]
    admin = {"Authorization": f"Bearer {tokens.mint('synthetic:platform-admin')}"}
    auditor = {"Authorization": f"Bearer {tokens.mint('synthetic:auditor')}"}
    created = await api.post(
        "/api/v1/access/role-assignments",
        headers=admin,
        json={
            "principal_type": "USER",
            "principal_ref": "synthetic:contract",
            "role_code": "AUDITOR",
            "scope": {
                "organisation_code": "SYNTH_ORG",
                "market_codes": None,
                "program_codes": None,
                "source_codes": None,
            },
            "reason": "contract",
            "expires_at": None,
        },
    )
    aid = created.json()["assignment_id"]
    calls = [
        ("GET", "/health/live", None, None),
        ("GET", "/health/ready", None, None),
        ("GET", "/api/v1/me", auditor, None),
        ("GET", "/api/v1/access/permissions", admin, None),
        ("GET", "/api/v1/access/roles", admin, None),
        ("GET", "/api/v1/access/role-assignments", admin, None),
        ("GET", f"/api/v1/access/role-assignments/{aid}", admin, None),
        (
            "POST",
            f"/api/v1/access/role-assignments/{aid}/revoke",
            admin,
            {"reason": "contract", "expected_row_version": 0},
        ),
        ("GET", "/api/v1/audit-events", auditor, None),
        ("POST", "/api/v1/audit-integrity/verifications", auditor, {}),
        # negative paths validate against Problem
        ("GET", "/api/v1/access/role-assignments", None, None),
        ("POST", "/api/v1/access/role-assignments", admin, {"bad": 1}),
        ("GET", "/api/v1/audit-events", admin, None),
    ]
    ops = {(m, p): op for m, p, op in specs.cp01_operations()}
    for method, path, headers, body in calls:
        r = await api.request(method, path, headers=headers, json=body)
        template = next(p for (m, p) in ops if m == method and _matches(p, path))
        schema = _schema_for(ops[(method, template)], r.status_code)
        assert schema is not None, (method, path, r.status_code)
        _validate(r.json(), schema)
    assert created.status_code == 201
    _validate(
        created.json(), _schema_for(ops[("POST", "/api/v1/access/role-assignments")], 201) or {}
    )


def _matches(template: str, path: str) -> bool:
    t, p = template.strip("/").split("/"), path.strip("/").split("/")
    return len(t) == len(p) and all(a == b or a.startswith("{") for a, b in zip(t, p, strict=True))

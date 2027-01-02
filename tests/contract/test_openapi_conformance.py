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
    """Implemented routes == CP-01 + CP-02 + every CP-03 and CP-04 operation (AC-F004-053,
    AC-F005-030, AC-F006-044)."""
    app = create_app(make_settings())
    implemented = {(m.upper(), p) for p, item in app.openapi()["paths"].items() for m in item}
    contract = {(m, p) for m, p, _ in specs.operations("CP-01", "CP-02")}
    cp03 = {(m, p) for m, p, _ in specs.operations("CP-03")}
    # Milestone 1 (CP-03B): programs, rule sets and reviews.
    m1 = {
        (m, p)
        for m, p in cp03
        if p.startswith(
            (
                "/api/v1/programs",
                "/api/v1/program-versions",
                "/api/v1/rule-set-versions",
                "/api/v1/configuration-reviews",
            )
        )
        and not p.endswith("/pending-case-reevaluations")
    }
    assert len(m1) == 33
    # Milestone 2 (CP-03D/E): library modules, conversation styles and surveys.
    m3_suffixes = ("/hold", "/hold/release", "/withdraw", "/affected-cases")
    m2 = {
        (m, p)
        for m, p in cp03
        if p.startswith(
            (
                "/api/v1/question-module",
                "/api/v1/conversation-profile",
                "/api/v1/surveys",
                "/api/v1/survey-versions",
            )
        )
        and not p.endswith(m3_suffixes)
    }
    by_type = {
        prefix: sum(1 for _m, p in m2 if p.startswith(f"/api/v1/{prefix}"))
        for prefix in ("question-module", "conversation-profile", "survey")
    }
    assert by_type == {"question-module": 18, "conversation-profile": 18, "survey": 19}
    # Milestone 3 (CP-03G): hold, release, withdraw, affected cases, the simulator, case
    # assignment, its decisions and detail, and the bulk re-check (AC-F005-030).
    m3 = cp03 - m1 - m2
    assert m3 == {
        ("POST", "/api/v1/survey-versions/{version_id}/hold"),
        ("POST", "/api/v1/survey-versions/{version_id}/hold/release"),
        ("POST", "/api/v1/survey-versions/{version_id}/withdraw"),
        ("GET", "/api/v1/survey-versions/{version_id}/affected-cases"),
        ("POST", "/api/v1/assignment-simulations"),
        ("POST", "/api/v1/callback-cases/{case_id}/assignment"),
        ("GET", "/api/v1/callback-cases/{case_id}/assignment-decisions"),
        ("GET", "/api/v1/callback-cases/{case_id}/assignment-decisions/{decision_id}"),
        ("POST", "/api/v1/programs/{program_id}/pending-case-reevaluations"),
    }
    # CP-04 Milestone 2 (CP-04E): synthetic conversation tests, the conversation flow and the
    # advanced workflow, context and trace reads (AC-F006-044). Nothing under a case.
    cp04 = {(m, p) for m, p, _ in specs.operations("CP-04")}
    assert cp04 == {
        ("GET", "/api/v1/conversation-tests"),
        ("POST", "/api/v1/conversation-tests"),
        ("GET", "/api/v1/conversation-tests/{test_id}"),
        ("POST", "/api/v1/conversation-tests/{test_id}/turns"),
        ("POST", "/api/v1/conversation-tests/{test_id}/end"),
        ("GET", "/api/v1/conversation-tests/{test_id}/summary"),
        ("GET", "/api/v1/conversation-tests/{test_id}/trace"),
        ("GET", "/api/v1/conversation-tests/{test_id}/context"),
        ("POST", "/api/v1/conversation-tests/{test_id}/tool-calls"),
        ("GET", "/api/v1/survey-versions/{version_id}/conversation-flow"),
        ("GET", "/api/v1/survey-versions/{version_id}/workflow-snapshot"),
        # CP-04 Milestone 3, owner decision M2-F2: saved synthetic customers (read only).
        ("GET", "/api/v1/survey-versions/{version_id}/test-customers"),
    }
    for _m, _p, op in specs.operations("CP-04"):
        assert op["x-permissions"] in (["call.test"], ["survey.read"], ["config.admin"])
    assert implemented == contract | cp03 | cp04
    # The routing picture is generated: nothing writes a graph (AC-F004-057).
    assert not any(p.endswith("/graph") and m != "GET" for m, p in implemented)
    assert not any("freeze" in p for _m, p in implemented)  # Submit is atomic (AC-F004-026)
    later = {(m, p) for m, p, _ in specs.operations("CP-05", "CP-06", "CP-08")}
    assert later
    assert not (implemented & later)
    for _m, _p, op in specs.operations("CP-01", "CP-02"):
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


async def test_cp02_responses_validate_against_contract(
    api: httpx.AsyncClient, database: Database
) -> None:
    """CP-02 contract gate (contract 0.3.0): every CP-02 operation's success and error responses
    validate against the specs' response schemas (CP-01 in-house approach; no Schemathesis)."""
    from tests.support import cp02

    world = await cp02.cp02_world(api, database)
    sup, ops, admin = cp02.staff("supervisor"), cp02.staff("ops"), cp02.staff("platform-admin")
    src = cp02.source_a()
    created = await api.post("/api/v1/callback-requests", headers=src, json=cp02.insurance())
    cid = created.json()["case_id"]
    pending = await api.post("/api/v1/callback-requests", headers=src, json=cp02.follow_up())
    pid = pending.json()["case_id"]
    sid = str(world["A"].id)
    manual = cp02.follow_up("MAN-C-1") | {"source_code": "SYNTH_MANUAL"}
    calls: list[tuple[str, str, dict[str, str] | None, Any]] = [
        ("POST", "/api/v1/callback-requests", src, cp02.insurance()),  # 200 replay
        (
            "POST",
            "/api/v1/callback-requests",
            src,
            cp02.insurance() | {"phone_number": "+6581111111"},
        ),
        ("POST", "/api/v1/callback-requests", src, {"bad": 1}),
        ("POST", "/api/v1/callback-requests", None, cp02.insurance()),
        ("POST", "/api/v1/callback-requests", sup, cp02.insurance()),
        ("POST", "/api/v1/manual-callback-requests", ops, manual),
        ("POST", "/api/v1/manual-callback-requests", ops, manual | {"source_code": "NOPE"}),
        ("GET", "/api/v1/manual-intake/programs", ops, None),
        ("GET", "/api/v1/callback-cases", sup, None),
        ("GET", "/api/v1/callback-cases", admin, None),
        ("GET", f"/api/v1/callback-cases/{cid}", sup, None),
        ("GET", f"/api/v1/callback-cases/{pid}", sup, None),
        ("GET", f"/api/v1/callback-cases/{cid}", src, None),
        ("GET", "/api/v1/callback-cases/00000000-0000-4000-8000-000000000009", sup, None),
        ("GET", f"/api/v1/callback-cases/{cid}/timeline", sup, None),
        ("GET", f"/api/v1/callback-cases/{cid}/context", sup, None),
        ("GET", f"/api/v1/callback-cases/{cid}/context", ops, None),
        (
            "POST",
            f"/api/v1/callback-cases/{cid}/cancel",
            ops,
            {"reason_code": "OTHER", "expected_row_version": 0},
        ),
        (
            "POST",
            f"/api/v1/callback-cases/{cid}/cancel",
            ops,
            {"reason_code": "OTHER", "expected_row_version": 1},
        ),
        ("GET", "/api/v1/sources", admin, None),
        ("GET", f"/api/v1/sources/{sid}", admin, None),
        (
            "POST",
            "/api/v1/sources",
            admin,
            {
                "source_code": "SYNTH_CONTRACT",
                "source_type": "MANUAL",
                "is_synthetic": True,
                "identity_binding": None,
                "program_grants": [],
                "reason_code": "ONBOARDING",
            },
        ),
        (
            "POST",
            f"/api/v1/sources/{sid}/program-grants",
            admin,
            {
                "program_grants": [],
                "reason_code": "CONFIGURATION_CHANGE",
                "expected_row_version": 9,
            },
        ),
        (
            "POST",
            f"/api/v1/sources/{sid}/status",
            admin,
            {"active": True, "reason_code": "ONBOARDING", "expected_row_version": 0},
        ),
    ]
    ops_by_key = {(m, p): op for m, p, op in specs.operations("CP-02")}
    seen: set[tuple[str, str]] = set()
    for method, path, headers, body in calls:
        r = await api.request(method, path, headers=headers, json=body)
        template = next(p for (m, p) in ops_by_key if m == method and _matches(p, path))
        seen.add((method, template))
        schema = _schema_for(ops_by_key[(method, template)], r.status_code)
        assert schema is not None, (method, path, r.status_code, r.text)
        _validate(r.json(), schema)
    assert seen == set(ops_by_key), set(ops_by_key) - seen
    for name, status in (("02-insurance-submit.201.response.json", 201),):
        _validate(
            cp02.example(name),
            _schema_for(ops_by_key[("POST", "/api/v1/callback-requests")], status) or {},
        )

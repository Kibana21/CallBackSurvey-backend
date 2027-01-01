"""CP-03 Milestone 3 test support: the survey selection fixture set and helpers for intake,
decisions, the simulator, assignment commands and holds."""

from __future__ import annotations

import copy
import json
from typing import Any

import httpx

from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.modules.organisation.service import get_by_code
from callbacksurvey.modules.surveys.synthetic_seed import load_manifest, seed_cp03
from tests.support import cp03, m2
from tests.support.cp02 import source_a, staff
from tests.support.cp03 import check

INTAKE = "/api/v1/callback-requests"
CASES = "/api/v1/callback-cases"
SIM = "/api/v1/assignment-simulations"
SUP, OPS, CHK, MKR = "supervisor", "ops", "checker", "maker"
PSV, SFU = "POST_SALE_VERIFICATION", "SERVICE_FOLLOW_UP"


def scenarios(program: str) -> dict[str, dict[str, Any]]:
    data = json.loads((m2.EXAMPLES / f"scenarios.{program}.json").read_text())
    return {s["scenario_id"]: s for s in data}


def customer(program: str, scenario_id: str) -> dict[str, Any]:
    """The synthetic customer record of a saved test scenario."""
    out: dict[str, Any] = copy.deepcopy(scenarios(program)[scenario_id]["variables"])
    return out


async def world(api: httpx.AsyncClient, database: Database) -> dict[str, Any]:
    """CP-03 personas, the fixture set and the survey selection set (calculated fields, rules,
    scenarios, conditional modules and the survey variants), all loaded through the lifecycle."""
    out = await cp03.world(api, database)
    settings: Settings = api.app.state.settings  # type: ignore[attr-defined]
    async with database.session() as s:
        org = await get_by_code(s, settings.organisation_code)
    assert org is not None
    out["fixture_counts"] = await seed_cp03(
        database, settings, org, load_manifest(), selection=True
    )
    return out


async def intake(
    api: httpx.AsyncClient,
    program: str,
    variables: dict[str, Any],
    ref: str,
    survey_code: str | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {
        "external_reference_id": ref,
        "program_code": program,
        "market_code": "SG",
        "phone_number": "+6580000001",
        "variables": variables,
    }
    if survey_code is not None:
        body["survey_code"] = survey_code
    return await api.post(INTAKE, headers=source_a(), json=body)


async def case(api: httpx.AsyncClient, case_id: str, who: str = SUP) -> dict[str, Any]:
    r = await api.get(f"{CASES}/{case_id}", headers=staff(who))
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


async def decisions(api: httpx.AsyncClient, case_id: str, who: str = SUP) -> dict[str, Any]:
    r = await api.get(f"{CASES}/{case_id}/assignment-decisions", headers=staff(who))
    assert r.status_code == 200, r.text
    body: dict[str, Any] = check(r, "listCaseAssignmentDecisions")
    return body


async def assign(
    api: httpx.AsyncClient,
    case_id: str,
    mode: str,
    reason: str = "OPERATIONAL_DECISION",
    survey_code: str | None = None,
    who: str = SUP,
    row_version: int | None = None,
) -> httpx.Response:
    if row_version is None:
        row_version = (await case(api, case_id))["row_version"]
    body: dict[str, Any] = {
        "mode": mode,
        "reason_code": reason,
        "expected_row_version": row_version,
    }
    if survey_code is not None:
        body["survey_code"] = survey_code
    return await api.post(f"{CASES}/{case_id}/assignment", headers=staff(who), json=body)


async def live_rule_set(api: httpx.AsyncClient, program: str) -> tuple[str, dict[str, Any]]:
    """(live program version id, live rule-set version of it)."""
    p = await cp03.program_by_code(api, program)
    pv = p["active_version"]["version_id"]
    r = await api.get(f"{cp03.PV}/{pv}/rule-sets", headers=staff(MKR))
    page = check(r, "listRuleSetVersions")
    ref = next(i for i in page["items"] if i["state"] == "ACTIVE")
    r = await api.get(f"{cp03.RS}/{ref['version_id']}", headers=staff(MKR))
    body: dict[str, Any] = check(r, "getRuleSetVersion")
    return pv, body


async def new_rule_draft(api: httpx.AsyncClient, program: str) -> tuple[str, dict[str, Any]]:
    """A rule-set draft for the live program version, copied from its live rule set."""
    pv, live = await live_rule_set(api, program)
    r = await api.post(
        f"{cp03.PV}/{pv}/rule-sets",
        headers=staff(MKR),
        json={"based_on_version_id": live["version_id"]},
    )
    assert r.status_code == 201, r.text
    body: dict[str, Any] = check(r, "createRuleSetVersionDraft")
    return pv, body


async def save_rules(
    api: httpx.AsyncClient,
    draft: dict[str, Any],
    document: dict[str, Any],
    test_scenarios: list[dict[str, Any]],
) -> dict[str, Any]:
    r = await api.put(
        f"{cp03.RS}/{draft['version_id']}",
        headers=staff(MKR),
        json={
            "expected_row_version": draft["row_version"],
            "rule_document": document,
            "test_scenarios": test_scenarios,
        },
    )
    assert r.status_code == 200, r.text
    body: dict[str, Any] = check(r, "updateRuleSetVersionDraft")
    return body


async def validate_rules(api: httpx.AsyncClient, version_id: str) -> dict[str, Any]:
    r = await api.post(f"{cp03.RS}/{version_id}/validate", headers=staff(MKR))
    assert r.status_code == 200, r.text
    body: dict[str, Any] = check(r, "validateRuleSetVersion")
    return body


async def release_rules(api: httpx.AsyncClient, draft: dict[str, Any]) -> dict[str, Any]:
    """Submit (acknowledging every warning), approve as the checker and publish."""
    pending = await cp03.submit(api, draft, base=cp03.RS)
    r = await cp03.approve(api, pending, base=cp03.RS)
    assert r.status_code == 200, r.text
    r = await cp03.publish(api, r.json(), base=cp03.RS)
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


async def simulate(
    api: httpx.AsyncClient,
    program_version_id: str,
    rule_set_version_id: str,
    variables: dict[str, Any],
    who: str = OPS,
    requested: str | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {
        "program_version_id": program_version_id,
        "rule_set_version_id": rule_set_version_id,
        "variables": variables,
    }
    if requested is not None:
        body["requested_survey_code"] = requested
    return await api.post(SIM, headers=staff(who), json=body)

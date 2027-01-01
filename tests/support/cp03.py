"""CP-03 Milestone 1 test support: personas, contract-checked requests, draft helpers."""

from __future__ import annotations

import copy
from typing import Any

import httpx
import jsonschema

from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.modules.access.scope import Scope
from callbacksurvey.modules.access.service import (
    Actor,
    CreateCommand,
    create_assignment,
    load_catalogue,
)
from tests.support import cp02, specs
from tests.support.cp02 import staff

MKR_A, MKR_B, MKR_MY, CHK = "maker", "maker-b", "maker-my", "checker"
PROGRAMS = "/api/v1/programs"
PV = "/api/v1/program-versions"
RS = "/api/v1/rule-set-versions"
REVIEWS = "/api/v1/configuration-reviews"
_OPS: dict[str, dict[str, Any]] = {}


async def grant(
    db: Database,
    settings: Settings,
    sub: str,
    role: str,
    markets: tuple[str, ...] | None,
    programs: tuple[str, ...] | None = None,
) -> None:
    org_id, writer = await cp02.org_writer(db, settings)
    async with db.session() as s:
        grants = (await load_catalogue(s)).index
    async with db.unit_of_work() as s:
        await create_assignment(
            s,
            organisation_id=org_id,
            organisation_code=settings.organisation_code,
            actor=Actor(actor_ref="system:test", subject=None, groups=()),
            cmd=CreateCommand(
                "USER",
                f"synthetic:{sub}",
                role,
                Scope(settings.organisation_code, markets, programs),
                "synthetic test fixture",
                None,
            ),
            grants=grants,
            writer=writer,
            now=writer.clock.now(),
        )


async def world(api: httpx.AsyncClient, database: Database) -> dict[str, Any]:
    """CP-02 world plus a second SG maker and an MY-only maker."""
    out: dict[str, Any] = dict(await cp02.cp02_world(api, database))
    settings: Settings = api.app.state.settings  # type: ignore[attr-defined]
    await grant(database, settings, MKR_B, "SURVEY_MAKER", ("SG",))
    await grant(database, settings, MKR_MY, "SURVEY_MAKER", ("MY",))
    return out


def _operation(operation_id: str) -> dict[str, Any]:
    if not _OPS:
        for _m, _p, op in specs.operations("CP-03"):
            _OPS[op["operationId"]] = op
    return _OPS[operation_id]


def check(response: httpx.Response, operation_id: str) -> Any:
    """Validate the response body against the contract's schema for this status (AC-F004-053)."""
    op = _operation(operation_id)
    declared = op["responses"].get(str(response.status_code))
    assert declared is not None, f"{operation_id}: undeclared status {response.status_code}"
    components = specs.openapi()["components"]
    if "$ref" in declared:
        declared = components["responses"][declared["$ref"].split("/")[-1]]
    content = declared.get("content", {})
    media = content.get("application/json") or content.get("application/problem+json")
    body = response.json()
    jsonschema.Draft202012Validator(
        {"components": components, **media["schema"]},
        format_checker=jsonschema.FormatChecker(),
    ).validate(body)
    return body


async def program_by_code(api: httpx.AsyncClient, code: str, who: str = MKR_A) -> dict[str, Any]:
    r = await api.get(PROGRAMS, headers=staff(who))
    page = check(r, "listPrograms")
    found: dict[str, Any] = next(p for p in page["items"] if p["program_code"] == code)
    return found


async def draft_from_live(
    api: httpx.AsyncClient, code: str, *, carry: bool = True, who: str = MKR_A
) -> dict[str, Any]:
    program = await program_by_code(api, code, who)
    r = await api.post(
        f"{PROGRAMS}/{program['program_id']}/versions",
        headers=staff(who),
        json={
            "based_on_version_id": program["active_version"]["version_id"],
            "carry_forward_rules": carry,
        },
    )
    assert r.status_code == 201, r.text
    body: dict[str, Any] = check(r, "createProgramVersionDraft")
    return body


def with_field(draft: dict[str, Any], name: str, node: dict[str, Any]) -> dict[str, Any]:
    """Save body for a program draft with one extra top-level customer field."""
    schema = copy.deepcopy(draft["input_schema"])
    schema["properties"][name] = node
    return {
        "expected_row_version": draft["row_version"],
        "input_schema": schema,
        "program_document": draft["program_document"],
        "manual_intake_allowed": draft["manual_intake_allowed"],
    }


OPTIONAL_FIELD = {
    "type": "string",
    "title": "Preferred contact window",
    "enum": ["MORNING", "AFTERNOON", "EVENING"],
    "x-classification": "INTERNAL",
}


async def save(api: httpx.AsyncClient, draft: dict[str, Any], body: dict[str, Any]) -> Any:
    r = await api.put(f"{PV}/{draft['version_id']}", headers=staff(MKR_A), json=body)
    assert r.status_code == 200, r.text
    return check(r, "updateProgramVersionDraft")


async def acks(api: httpx.AsyncClient, base: str, version_id: str) -> list[dict[str, str]]:
    r = await api.post(f"{base}/{version_id}/validate", headers=staff(MKR_A))
    assert r.status_code == 200, r.text
    return [
        {"code": f["code"], "pointer": f["pointer"]}
        for f in r.json()["findings"]
        if f["severity"] == "W"
    ]


async def submit(
    api: httpx.AsyncClient, version: dict[str, Any], *, base: str = PV, who: str = MKR_A
) -> dict[str, Any]:
    r = await api.post(
        f"{base}/{version['version_id']}/submit",
        headers=staff(who),
        json={
            "expected_row_version": version["row_version"],
            "change_note": "Synthetic change for a test",
            "acknowledged_warnings": await acks(api, base, version["version_id"]),
        },
    )
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


async def approve(
    api: httpx.AsyncClient, version: dict[str, Any], *, base: str = PV, who: str = CHK
) -> httpx.Response:
    return await api.post(
        f"{base}/{version['version_id']}/approve",
        headers=staff(who),
        json={
            "expected_row_version": version["row_version"],
            "expected_content_hash": version["content_hash"],
        },
    )


async def publish(
    api: httpx.AsyncClient, version: dict[str, Any], *, base: str = PV
) -> httpx.Response:
    return await api.post(
        f"{base}/{version['version_id']}/publish",
        headers=staff(CHK),
        json={"expected_row_version": version["row_version"]},
    )


async def released(api: httpx.AsyncClient, code: str = "SERVICE_FOLLOW_UP") -> dict[str, Any]:
    """Draft from the live version with one optional field, submitted, approved and published."""
    draft = await draft_from_live(api, code)
    saved = await save(api, draft, with_field(draft, "contact_window", OPTIONAL_FIELD))
    pending = await submit(api, saved)
    approved = await approve(api, pending)
    assert approved.status_code == 200, approved.text
    live = await publish(api, approved.json())
    assert live.status_code == 200, live.text
    body: dict[str, Any] = live.json()
    return body

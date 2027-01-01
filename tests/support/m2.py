"""CP-03 Milestone 2 test support: the fixture world and helpers for modules, styles, surveys."""

from __future__ import annotations

import copy
import json
from typing import Any

import httpx

from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.modules.organisation.service import get_by_code
from callbacksurvey.modules.surveys.synthetic_seed import load_manifest, seed_cp03
from tests.support import cp02, cp03
from tests.support.cp02 import SPECS, staff
from tests.support.cp03 import CHK, MKR_A, check

MODULES = "/api/v1/question-modules"
MV = "/api/v1/question-module-versions"
PROFILES = "/api/v1/conversation-profiles"
CPV = "/api/v1/conversation-profile-versions"
SURVEYS = "/api/v1/surveys"
SV = "/api/v1/survey-versions"
EXAMPLES = SPECS / "04-contracts" / "examples" / "cp03"
# (collection, version base, contract names)
TYPES: dict[str, tuple[str, str, str, str, str]] = {
    "module": (MODULES, MV, "Module", "module_id", "module_code"),
    "profile": (PROFILES, CPV, "ConversationProfile", "profile_id", "profile_code"),
    "survey": (SURVEYS, SV, "Survey", "survey_id", "survey_code"),
}


def example(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((EXAMPLES / name).read_text())
    return data


async def load_fixtures(api: httpx.AsyncClient, database: Database) -> dict[str, int]:
    """The whole CP-03 fixture set, loaded through the authoring and lifecycle services."""
    settings: Settings = api.app.state.settings  # type: ignore[attr-defined]
    async with database.session() as s:
        org = await get_by_code(s, settings.organisation_code)
    assert org is not None
    return await seed_cp03(database, settings, org, load_manifest())


async def world(api: httpx.AsyncClient, database: Database) -> dict[str, Any]:
    """CP-03 personas plus the CP-03 fixture set."""
    out = await cp03.world(api, database)
    out["fixture_counts"] = await load_fixtures(api, database)
    return out


async def by_code(api: httpx.AsyncClient, kind: str, code: str, who: str = MKR_A) -> dict[str, Any]:
    base, _vb, name, _id, code_attr = TYPES[kind]
    plural = {"Module": "Modules", "Survey": "Surveys"}.get(name, f"{name}s")
    r = await api.get(base, headers=staff(who), params={"limit": 100})
    page = check(r, f"list{plural}")
    found: dict[str, Any] = next(i for i in page["items"] if i[code_attr] == code)
    return found


async def get_version(
    api: httpx.AsyncClient, kind: str, version_id: str, who: str = MKR_A
) -> dict[str, Any]:
    _base, vb, name, _id, _code = TYPES[kind]
    r = await api.get(f"{vb}/{version_id}", headers=staff(who))
    assert r.status_code == 200, r.text
    body: dict[str, Any] = check(r, f"get{name}Version")
    return body


async def create(
    api: httpx.AsyncClient, what: str, code: str, title: str, who: str = MKR_A, **extra: Any
) -> dict[str, Any]:
    """Create the artefact and return its draft version 1."""
    base, _vb, name, _id, code_attr = TYPES[what]
    r = await api.post(
        base,
        headers=staff(who),
        json={code_attr: code, "market_code": "SG", "title": title, **extra},
    )
    assert r.status_code == 201, r.text
    artefact = check(r, f"create{name}")
    return await get_version(api, what, artefact["draft_version"]["version_id"], who)


async def new_draft(
    api: httpx.AsyncClient, kind: str, code: str, who: str = MKR_A
) -> dict[str, Any]:
    """A new draft copied from the live version of a fixture artefact."""
    base, _vb, name, id_name, _code = TYPES[kind]
    artefact = await by_code(api, kind, code, who)
    r = await api.post(
        f"{base}/{artefact[id_name]}/versions",
        headers=staff(who),
        json={"based_on_version_id": artefact["active_version"]["version_id"]},
    )
    assert r.status_code == 201, r.text
    body: dict[str, Any] = check(r, f"create{name}VersionDraft")
    return body


def save_body(kind: str, version: dict[str, Any], document: dict[str, Any], **over: Any) -> Any:
    body: dict[str, Any] = {
        "expected_row_version": version["row_version"],
        "definition_document": document,
    }
    if kind != "profile":
        body["reference_program_version_id"] = version.get("reference_program_version_id")
    if kind == "survey":
        body["title"] = version["title"]
    return {**body, **over}


async def save(
    api: httpx.AsyncClient,
    kind: str,
    version: dict[str, Any],
    document: dict[str, Any],
    who: str = MKR_A,
    **over: Any,
) -> dict[str, Any]:
    _base, vb, name, _id, _code = TYPES[kind]
    r = await api.put(
        f"{vb}/{version['version_id']}",
        headers=staff(who),
        json=save_body(kind, version, document, **over),
    )
    assert r.status_code == 200, r.text
    body: dict[str, Any] = check(r, f"update{name}VersionDraft")
    return body


async def validate(
    api: httpx.AsyncClient, kind: str, version_id: str, who: str = MKR_A
) -> dict[str, Any]:
    _base, vb, name, _id, _code = TYPES[kind]
    r = await api.post(f"{vb}/{version_id}/validate", headers=staff(who))
    assert r.status_code == 200, r.text
    body: dict[str, Any] = check(r, f"validate{name}Version")
    return body


def found(report: dict[str, Any], severity: str = "E") -> set[tuple[str, str]]:
    return {(f["code"], f["pointer"]) for f in report["findings"] if f["severity"] == severity}


def codes(report: dict[str, Any], severity: str = "E") -> set[str]:
    return {f["code"] for f in report["findings"] if f["severity"] == severity}


async def checked(
    api: httpx.AsyncClient,
    kind: str,
    version: dict[str, Any],
    document: dict[str, Any],
    **over: Any,
) -> dict[str, Any]:
    """Save a document and return its validation report."""
    saved = await save(api, kind, version, document, **over)
    version.update(saved)
    return await validate(api, kind, saved["version_id"])


async def release(
    api: httpx.AsyncClient, kind: str, version: dict[str, Any], who: str = MKR_A
) -> dict[str, Any]:
    """Submit (accepting every warning), approve as the checker and publish."""
    _base, vb, _name, _id, _code = TYPES[kind]
    pending = await cp03.submit(api, version, base=vb, who=who)
    approved = await cp03.approve(api, pending, base=vb)
    assert approved.status_code == 200, approved.text
    live = await cp03.publish(api, approved.json(), base=vb)
    assert live.status_code == 200, live.text
    body: dict[str, Any] = live.json()
    return body


async def program_version_id(api: httpx.AsyncClient, code: str) -> str:
    program = await cp03.program_by_code(api, code)
    return str(program["active_version"]["version_id"])


def clone(document: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(document)


def question(key: str, **over: Any) -> dict[str, Any]:
    """A valid required Yes/No question with the interface's defaults."""
    return {
        "key": key,
        "title": key.replace("_", " ").capitalize(),
        "type": "YES_NO",
        "prompt": {"en": f"Synthetic question {key}?"},
        "wording_mode": "PARAPHRASE",
        "required": True,
        "clarification": {"max": 1},
        "on_decline": "END_UNVERIFIABLE",
        **over,
    }


def inline(
    alias: str, *steps: dict[str, Any], kind: str = "STANDARD", **over: Any
) -> dict[str, Any]:
    return {
        "alias": alias,
        "inline": {
            "kind": kind,
            "title": alias.replace("_", " ").capitalize(),
            "steps": list(steps),
            **over,
        },
    }


__all__ = ["CHK", "MKR_A", "cp02", "cp03"]

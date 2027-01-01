"""Covers the owner's Milestone 1 corrections of 1 Jan 2027: AC-F004-040 and -070 (`test_only`
returned in the release evidence), AC-F004-092 (author-controlled customer field order) and
AC-F004-093 (program retirement never breaks grants, unresolved cases or history)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from tests.support import cp02, cp03
from tests.support.cp02 import staff
from tests.support.cp03 import CHK, MKR_A, PV, REVIEWS, check

pytestmark = pytest.mark.db
SFU = "SERVICE_FOLLOW_UP"
INTAKE = "/api/v1/callback-requests"
CASES = "/api/v1/callback-cases"
DIFF = "getProgramVersionDiff"
CASE_DIGEST = (
    "SELECT md5(string_agg(t::text, '|' ORDER BY t::text)) FROM ("
    "SELECT c::text FROM callback_cases c UNION ALL "
    "SELECT s::text FROM case_context_snapshots s UNION ALL "
    "SELECT a::text FROM case_assignments a) AS x(t)"
)


@pytest.fixture
async def world(api: httpx.AsyncClient, database: Database) -> dict[str, Any]:
    return await cp03.world(api, database)


async def scalar(database: Database, sql: str, **params: Any) -> Any:
    async with database.session() as s:
        return await s.scalar(text(sql), params)


def save_body(draft: dict[str, Any], **document: Any) -> dict[str, Any]:
    return {
        "expected_row_version": draft["row_version"],
        "input_schema": draft["input_schema"],
        "program_document": {**draft["program_document"], **document},
        "manual_intake_allowed": draft["manual_intake_allowed"],
    }


async def test_release_evidence_returns_test_only(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-040, -070: the flag is in the API evidence of the version and of its bundle."""
    draft = await cp03.draft_from_live(api, SFU)
    pending = await cp03.submit(api, draft)
    review = check(
        await api.get(f"{REVIEWS}/{pending['current_review_id']}", headers=staff(CHK)),
        "getConfigurationReview",
    )
    assert review["evidence"]["test_only"] is True
    assert [e["test_only"] for e in review["bundle_evidence"]] == [True]
    # No request can set it: the submit command has no such field.
    r = await api.post(
        f"{PV}/{pending['version_id']}/approve",
        headers=staff(CHK),
        json={
            "expected_row_version": pending["row_version"],
            "expected_content_hash": pending["content_hash"],
            "test_only": False,
        },
    )
    assert r.status_code == 422


async def test_field_order_is_explicit_and_survives_the_lifecycle(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-092: order is stored in the program document and applied wherever the schema is
    served; technical names and the schema hash do not change."""
    draft = await cp03.draft_from_live(api, SFU)
    stored = list(draft["input_schema"]["properties"])
    assert sorted(stored) == sorted(["customer", "service_request", "follow_up", "campaign_code"])
    top = ["campaign_code", "follow_up", "customer", "service_request"]
    request = ["closed_at", "category", "ticket_reference", "channel"]
    body = save_body(draft, field_order={"": top, "/service_request": request})
    saved = await cp03.save(api, draft, body)
    assert list(saved["input_schema"]["properties"]) == top
    assert list(saved["input_schema"]["properties"]["service_request"]["properties"]) == request
    assert saved["program_document"]["field_order"][""] == top

    # A partial list puts the named fields first and keeps the others; nothing is lost.
    partial = await cp03.save(api, saved, save_body(saved, field_order={"": ["follow_up"]}))
    assert next(iter(partial["input_schema"]["properties"])) == "follow_up"
    assert sorted(partial["input_schema"]["properties"]) == sorted(top)
    saved = await cp03.save(
        api, partial, save_body(partial, field_order={"": top, "/service_request": request})
    )

    # Names that do not exist are reported; the draft cannot be submitted with them.
    bad = await cp03.save(
        api, saved, save_body(saved, field_order={"": [*top, "ghost"], "/nowhere": ["x"]})
    )
    report = (await api.post(f"{PV}/{bad['version_id']}/validate", headers=staff(MKR_A))).json()
    assert sorted(
        (f["code"], f["pointer"], f["params"]["reason"])
        for f in report["findings"]
        if f["severity"] == "E"
    ) == [
        ("PRG-004", "/field_order//4", "unknown_field"),
        ("PRG-004", "/field_order/~1nowhere", "unknown_group"),
    ]
    saved = await cp03.save(
        api, bad, save_body(bad, field_order={"": top, "/service_request": request})
    )

    # The difference view reports a re-arrangement once, in words a reviewer can read, and
    # does not count the bookkeeping list as an added item.
    diff = check(await api.get(f"{PV}/{saved['version_id']}/diff", headers=staff(MKR_A)), DIFF)
    assert diff["summary"] == {"added": 0, "changed": 2, "removed": 0}  # one per group moved
    by_pointer = {e["pointer"]: e for e in diff["entries"]}
    assert sorted(by_pointer) == ["/field_order/", "/field_order/~1service_request"]
    assert {e["document"] for e in diff["entries"]} == {"program_document"}
    assert by_pointer["/field_order/"]["after"] == top
    assert sorted(by_pointer["/field_order/"]["before"]) == sorted(top)

    pending = await cp03.submit(api, saved)
    approved = await cp03.approve(api, pending)
    live = (await cp03.publish(api, approved.json())).json()
    assert live["state"] == "ACTIVE"
    review = (await api.get(f"{REVIEWS}/{pending['current_review_id']}", headers=staff(CHK))).json()
    assert review["evidence"]["diff_summary"] == {"added": 0, "changed": 2, "removed": 0}
    assert list(live["input_schema"]["properties"]) == top
    # Same fields as before: the order is not part of the input schema or its hash.
    schema_hash = await scalar(
        database,
        "SELECT count(DISTINCT input_schema_hash) FROM program_versions v JOIN programs p "
        "ON p.id = v.program_id WHERE p.program_code = :c",
        c=SFU,
    )
    assert schema_hash == 1

    # Manual intake form, and a new draft copied from the live version, keep the order.
    programs = (await api.get("/api/v1/manual-intake/programs", headers=staff("ops"))).json()
    sfu = next(p for p in programs["items"] if p["program_code"] == SFU)
    assert list(sfu["input_schema"]["properties"]) == top
    assert list(sfu["input_schema"]["properties"]["service_request"]["properties"]) == request
    again = await cp03.draft_from_live(api, SFU)
    assert list(again["input_schema"]["properties"]) == top
    # Adding a field records its place but is reported as one added field, not as a re-ordering.
    added = await cp03.save(
        api,
        again,
        {
            **cp03.with_field(again, "contact_window", cp03.OPTIONAL_FIELD),
            "program_document": {
                **again["program_document"],
                "field_order": {"": [*top, "contact_window"], "/service_request": request},
            },
        },
    )
    assert list(added["input_schema"]["properties"])[-1] == "contact_window"
    diff = check(await api.get(f"{PV}/{added['version_id']}/diff", headers=staff(MKR_A)), DIFF)
    assert diff["summary"] == {"added": 1, "changed": 0, "removed": 0}
    assert diff["entries"][0]["document"] == "input_schema"
    assert again["program_document"]["field_order"]["/service_request"] == request
    # A request in any property order is still accepted under the reordered version.
    r = await api.post(INTAKE, headers=cp02.source_a(), json=cp02.follow_up("SFU-REQ-ORDER-1"))
    assert r.status_code == 201, r.text


async def test_retirement_keeps_grants_cases_and_history_intact(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-093: retiring is refused while something still operates on the version and never
    changes a case, snapshot, assignment or version row's content."""
    r = await api.post(INTAKE, headers=cp02.source_a(), json=cp02.follow_up("SFU-REQ-RETIRE-1"))
    assert r.status_code == 201, r.text
    case_id = r.json()["case_id"]
    live = await cp03.released(api)  # v2 live, v1 replaced; the case stays pinned to v1
    program = await cp03.program_by_code(api, SFU)
    v1_id = await scalar(
        database, "SELECT program_version_id::text FROM callback_cases WHERE id = :i", i=case_id
    )
    assert v1_id != live["version_id"]
    digest = await scalar(database, CASE_DIGEST)

    async def retire(version_id: str, reason: str = "REPLACED") -> httpx.Response:
        version = (await api.get(f"{PV}/{version_id}", headers=staff(CHK))).json()
        return await api.post(
            f"{PV}/{version_id}/retire",
            headers=staff(CHK),
            json={"expected_row_version": version["row_version"], "reason_code": reason},
        )

    # Live version: an active source is still granted the program.
    r = await retire(live["version_id"], "NO_LONGER_USED")
    body = check(r, "retireProgramVersion")
    assert (r.status_code, body["code"]) == (409, "IN_USE")
    assert "ACTIVE_SOURCE_GRANT" in body["detail"]
    # Replaced version: a case that is not closed or cancelled is still pinned to it.
    r = await retire(v1_id)
    body = check(r, "retireProgramVersion")
    assert (r.status_code, body["code"]) == (409, "IN_USE")
    assert body["detail"] == "UNRESOLVED_CASES"
    assert await scalar(database, "SELECT state FROM program_versions WHERE id = :i", i=v1_id) == (
        "SUPERSEDED"
    )
    # The maker cannot retire at all.
    version = (await api.get(f"{PV}/{v1_id}", headers=staff(MKR_A))).json()
    r = await api.post(
        f"{PV}/{v1_id}/retire",
        headers=staff(MKR_A),
        json={"expected_row_version": version["row_version"], "reason_code": "REPLACED"},
    )
    assert r.status_code == 403

    # Once the case is resolved (cancelled here), the replaced version can be retired.
    case = (await api.get(f"{CASES}/{case_id}", headers=staff("ops"))).json()
    r = await api.post(
        f"{CASES}/{case_id}/cancel",
        headers=staff("ops"),
        json={"reason_code": "SOURCE_WITHDRAWN", "expected_row_version": case["row_version"]},
    )
    assert r.status_code == 200, r.text
    digest = await scalar(database, CASE_DIGEST)
    r = await retire(v1_id)
    assert check(r, "retireProgramVersion")["state"] == "ARCHIVED"
    # History is intact: the case, its snapshot and its pinned version are unchanged and readable.
    assert await scalar(database, CASE_DIGEST) == digest
    assert (
        await scalar(
            database, "SELECT program_version_id::text FROM callback_cases WHERE id = :i", i=case_id
        )
        == v1_id
    )
    archived = check(await api.get(f"{PV}/{v1_id}", headers=staff(CHK)), "getProgramVersion")
    assert archived["state"] == "ARCHIVED"
    assert archived["input_schema"]["properties"]
    assert (await api.get(f"{CASES}/{case_id}", headers=staff("ops"))).status_code == 200
    assert program["program_id"]

"""Covers (Milestone 1 parts, programs and version-1 rule sets): AC-F004-001, -003, -004, -005,
-007, -026, -033, -034, -035, -037, -038, -039, -040, -041, -044, -046, -053, -055, -063, -064,
-065, -070; AC-F004-084, -085 (program side); AC-F005-043. TC ids as the criteria.

Every response is validated against the contract schema for its operation and status."""

from __future__ import annotations

import copy
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from callbacksurvey.modules.configuration import faults
from tests.support import cp02, cp03
from tests.support.cp02 import staff
from tests.support.cp03 import CHK, MKR_A, MKR_B, MKR_MY, PROGRAMS, PV, REVIEWS, RS, check

pytestmark = pytest.mark.db
SFU = "SERVICE_FOLLOW_UP"
PSV = "POST_SALE_VERIFICATION"
INTAKE = "/api/v1/callback-requests"
STRUCTURE_SQL = (
    "SELECT md5(string_agg(table_name || '.' || column_name || ':' || data_type, ',' "
    "ORDER BY table_name, ordinal_position)) FROM information_schema.columns "
    "WHERE table_schema = current_schema()"
)


@pytest.fixture
async def world(api: httpx.AsyncClient, database: Database) -> dict[str, Any]:
    return await cp03.world(api, database)


async def scalar(database: Database, sql: str, **params: Any) -> Any:
    async with database.session() as s:
        return await s.scalar(text(sql), params)


async def audits(database: Database, action: str) -> int:
    return int(
        await scalar(database, "SELECT count(*) FROM audit_events WHERE action = :a", a=action)
    )


async def governance_counts(database: Database) -> tuple[int, int, int]:
    return (
        int(await scalar(database, "SELECT count(*) FROM configuration_reviews")),
        int(await scalar(database, "SELECT count(*) FROM configuration_lifecycle_events")),
        int(await scalar(database, "SELECT count(*) FROM configuration_version_authors")),
    )


async def get(api: httpx.AsyncClient, base: str, version_id: str, who: str = MKR_A) -> Any:
    r = await api.get(f"{base}/{version_id}", headers=staff(who))
    assert r.status_code == 200, r.text
    return check(r, "getProgramVersion" if base == PV else "getRuleSetVersion")


# --- the Milestone 1 walkthrough ------------------------------------------------------------


async def test_add_field_submit_approve_publish_then_intake(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-004/-007/-026/-034/-040/-046/-070, AC-F005-043: no migration, bundle atomic."""
    structure = await scalar(database, STRUCTURE_SQL)
    revision = await scalar(database, "SELECT version_num FROM alembic_version")
    before = await api.post(INTAKE, headers=cp02.source_a(), json=cp02.follow_up("SFU-REQ-M1-A"))
    assert before.status_code == 201, before.text
    old_case = await scalar(
        database,
        "SELECT md5(c::text) FROM callback_cases c WHERE id = :i",
        i=before.json()["case_id"],
    )
    program = await cp03.program_by_code(api, SFU)
    live_v1 = program["active_version"]["version_id"]

    draft = await cp03.draft_from_live(api, SFU)
    assert draft["state"] == "DRAFT"
    assert draft["version_no"] == 2
    assert draft["test_only"] is True
    assert draft["content_hash"] is None
    assert draft["bundled_rule_set"]["state"] == "DRAFT"
    rule = await get(api, RS, draft["bundled_rule_set"]["version_id"])
    assert rule["bundled_with_program_version"] is True
    assert rule["rule_document"] == {
        "allowed_survey_codes": ["SFU_STANDARD"],
        "default_survey_code": None,
    }

    # The maker selects the (not yet executable) survey as default: allowed, with a warning.
    r = await api.put(
        f"{RS}/{rule['version_id']}",
        headers=staff(MKR_A),
        json={
            "expected_row_version": rule["row_version"],
            "rule_document": {
                "allowed_survey_codes": ["SFU_STANDARD"],
                "default_survey_code": "SFU_STANDARD",
            },
            "test_scenarios": [],
        },
    )
    assert r.status_code == 200, r.text
    check(r, "updateRuleSetVersionDraft")
    saved = await cp03.save(
        api, draft, cp03.with_field(draft, "contact_window", cp03.OPTIONAL_FIELD)
    )
    assert saved["row_version"] == draft["row_version"] + 1
    assert saved["classification_map"]["/contact_window"] == "INTERNAL"

    report = check(
        await api.post(f"{PV}/{saved['version_id']}/validate", headers=staff(MKR_A)),
        "validateProgramVersion",
    )
    assert report["error_count"] == 0
    assert report["submittable"] is True
    assert {"ASN-015"} == {f["code"] for f in report["findings"]}  # survey has no live version

    command = {
        "expected_row_version": saved["row_version"],
        "change_note": "Add the preferred contact window",
        "acknowledged_warnings": [],
    }
    counts = await governance_counts(database)
    blocked = await api.post(
        f"{PV}/{saved['version_id']}/submit", headers=staff(MKR_A), json=command
    )
    assert blocked.status_code == 409
    problem = check(blocked, "submitProgramVersion")
    assert problem["code"] == "WARNINGS_NOT_ACKNOWLEDGED"
    assert problem["validation_report"]["warning_count"] == 1
    assert await governance_counts(database) == counts
    assert (await get(api, PV, saved["version_id"]))["state"] == "DRAFT"

    command["acknowledged_warnings"] = await cp03.acks(api, PV, saved["version_id"])
    ok = await api.post(f"{PV}/{saved['version_id']}/submit", headers=staff(MKR_A), json=command)
    assert ok.status_code == 200, ok.text
    pending = check(ok, "submitProgramVersion")
    assert pending["state"] == "PENDING_APPROVAL"
    assert pending["content_hash"]
    assert pending["bundled_rule_set"]["state"] == "PENDING_APPROVAL"
    # Submit's two transitions of both bundle members are one transaction.
    xmins = await scalar(
        database,
        "SELECT count(DISTINCT xmin::text) FROM configuration_lifecycle_events "
        "WHERE version_id IN (:p, :r) AND command IN ('FREEZE', 'SUBMIT')",
        p=pending["version_id"],
        r=rule["version_id"],
    )
    assert xmins == 1

    review = check(
        await api.get(f"{REVIEWS}/{pending['current_review_id']}", headers=staff(CHK)),
        "getConfigurationReview",
    )
    assert review["can_decide"] is True
    assert review["decision"] == "PENDING"
    assert [m["artefact_type"] for m in review["bundle"]] == ["PROGRAM", "ASSIGNMENT_RULE_SET"]
    evidence = review["evidence"]
    assert evidence["content_hash"] == pending["content_hash"]
    assert evidence["diff_against_version_id"] == live_v1
    assert evidence["diff_summary"] == {"added": 1, "changed": 0, "removed": 0}
    rule_evidence = review["bundle_evidence"][0]
    assert [
        (f["code"], f["acknowledged"]) for f in rule_evidence["validation_report"]["findings"]
    ] == [("ASN-015", True)]
    assert (
        await scalar(
            database,
            "SELECT bool_and((evidence->>'test_only')::boolean) FROM configuration_reviews",
        )
        is True
    )

    # The maker cannot approve or publish (permission), the checker can.
    assert (await cp03.approve(api, pending, who=MKR_A)).status_code == 403
    approved_r = await cp03.approve(api, pending)
    assert approved_r.status_code == 200, approved_r.text
    approved = check(approved_r, "approveProgramVersion")
    assert approved["state"] == "APPROVED"
    assert approved["bundled_rule_set"]["state"] == "APPROVED"
    live_r = await cp03.publish(api, approved)
    assert live_r.status_code == 200, live_r.text
    live = check(live_r, "publishProgramVersion")
    assert live["state"] == "ACTIVE"
    assert live["activated_at"]
    assert (await get(api, RS, rule["version_id"]))["state"] == "ACTIVE"
    previous = await get(api, PV, live_v1)
    assert previous["state"] == "SUPERSEDED"
    assert previous["superseded_at"] == live["activated_at"]
    one_tx = await scalar(
        database,
        "SELECT count(DISTINCT xmin::text) FROM program_versions WHERE id IN (:a, :b)",
        a=live["version_id"],
        b=live_v1,
    )
    assert one_tx == 1
    assert (
        await scalar(
            database,
            "SELECT count(*) FROM program_versions WHERE program_id = :p AND state = 'ACTIVE'",
            p=program["program_id"],
        )
        == 1
    )

    events = check(
        await api.get(f"{PV}/{live['version_id']}/lifecycle-events", headers=staff(CHK)),
        "listProgramVersionLifecycleEvents",
    )
    assert [e["command"] for e in events["items"]] == [
        "CREATE",
        "FREEZE",
        "SUBMIT",
        "APPROVE",
        "PUBLISH",
    ]
    assert [e["to_state"] for e in events["items"]][1:3] == ["STAGING", "PENDING_APPROVAL"]
    for action, expected in (
        ("config.version.created", 2),
        ("config.version.saved", 2),
        ("config.version.submitted", 2),
        ("config.version.approved", 2),
        ("config.version.published", 2),
        ("config.version.superseded", 1),
    ):
        assert await audits(database, action) == expected, action
    details = await scalar(
        database,
        "SELECT string_agg(details::text, ' ') FROM audit_events WHERE action LIKE 'config.%'",
    )
    assert "contact window" not in details
    assert "Preferred" not in details

    # No database structure changed, the earlier case is untouched, the new field is accepted.
    assert await scalar(database, STRUCTURE_SQL) == structure
    assert await scalar(database, "SELECT version_num FROM alembic_version") == revision
    assert (
        await scalar(
            database,
            "SELECT md5(c::text) FROM callback_cases c WHERE id = :i",
            i=before.json()["case_id"],
        )
        == old_case
    )
    body = cp02.follow_up("SFU-REQ-M1-B")
    body["variables"]["contact_window"] = "EVENING"
    after = await api.post(INTAKE, headers=cp02.source_a(), json=body)
    assert after.status_code == 201, after.text
    case = await api.get(
        f"/api/v1/callback-cases/{after.json()['case_id']}", headers=staff("supervisor")
    )
    assert case.json()["status"] == "PENDING_ASSIGNMENT"
    assert case.json()["assignment_reason"] == "NO_ACTIVE_SURVEY_VERSION"
    assert (
        await scalar(
            database,
            "SELECT program_version_id::text FROM callback_cases WHERE id = :i",
            i=after.json()["case_id"],
        )
        == live["version_id"]
    )
    bad = copy.deepcopy(body)
    bad["external_reference_id"] = "SFU-REQ-M1-C"
    bad["variables"]["contact_window"] = "MIDNIGHT"
    assert (await api.post(INTAKE, headers=cp02.source_a(), json=bad)).status_code == 422
    # The placeholder survey is still non-executable and untouched (F-12).
    assert (
        await scalar(
            database,
            "SELECT count(*) FROM survey_versions WHERE definition_document IS NOT NULL",
        )
        == 0
    )


# --- program creation and metadata ----------------------------------------------------------


async def test_create_program_metadata_and_refusals(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-001, -033 (program, rule set), -055, -085 (program side)."""
    body = {
        "program_code": "APPOINTMENT_CONFIRMATION",
        "market_code": "SG",
        "title": "Appointments",
    }
    r = await api.post(PROGRAMS, headers=staff(MKR_A), json=body)
    assert r.status_code == 201, r.text
    program = check(r, "createProgram")
    assert program["test_only"] is True
    assert program["draft_version"]["version_no"] == 1
    assert program["active_version"] is None
    assert (await api.post(PROGRAMS, headers=staff(MKR_A), json=body)).json()["code"] == "CONFLICT"
    draft = await get(api, PV, program["draft_version"]["version_id"])
    assert draft["bundled_rule_set"] is not None

    document = {
        "description": "Synthetic appointment confirmations",
        "owner_unit": "Synthetic service unit",
        "tags": ["synthetic"],
        "context_notes": "Synthetic fixture.",
        "derived_facts": [],
        "verification_required": True,
        "field_sharing_limits": {"input:/branch_code": "IMMEDIATE"},
    }
    schema = copy.deepcopy(draft["input_schema"])
    schema["properties"]["branch_code"] = {
        "type": "string",
        "title": "Branch code",
        "maxLength": 12,
        "x-classification": "INTERNAL",
    }
    save = {
        "expected_row_version": draft["row_version"],
        "input_schema": schema,
        "program_document": document,
        "manual_intake_allowed": True,
    }
    r = await api.put(f"{PV}/{draft['version_id']}", headers=staff(MKR_A), json=save)
    saved = check(r, "updateProgramVersionDraft")
    assert saved["program_document"] == document
    assert saved["manual_intake_allowed"] is True
    assert await audits(database, "config.version.saved") == 1
    report = (await api.post(f"{PV}/{draft['version_id']}/validate", headers=staff(MKR_A))).json()
    assert report["error_count"] == 0, report

    # test_only is read-only for everyone: the contract has no writable flag.
    for who in (MKR_A, CHK, "platform-admin", "supervisor"):
        r = await api.put(
            f"{PV}/{draft['version_id']}", headers=staff(who), json={**save, "test_only": False}
        )
        assert r.status_code in (403, 422), (who, r.text)
    r = await api.put(
        f"{PV}/{draft['version_id']}",
        headers=staff(MKR_A),
        json={**save, "expected_row_version": saved["row_version"], "test_only": False},
    )
    assert r.status_code == 422
    assert r.json()["errors"][0]["code"] == "unknown_field"
    r = await api.put(
        f"{PV}/{draft['version_id']}",
        headers=staff(MKR_A),
        json={**save, "expected_row_version": saved["row_version"], "program_code": "OTHER"},
    )
    assert r.status_code == 422
    assert (await get(api, PV, draft["version_id"]))["row_version"] == saved["row_version"]

    # Sharing limit for a field the program does not define; non-boolean verification flag.
    broken = copy.deepcopy(document)
    broken["field_sharing_limits"] = {"input:/no_such_field": "IMMEDIATE"}
    broken["verification_required"] = "yes"
    r = await api.put(
        f"{PV}/{draft['version_id']}",
        headers=staff(MKR_A),
        json={**save, "expected_row_version": saved["row_version"], "program_document": broken},
    )
    assert r.status_code == 200
    findings = (
        await api.post(f"{PV}/{draft['version_id']}/validate", headers=staff(MKR_A))
    ).json()["findings"]
    assert ("PRG-004", "/field_sharing_limits/input:~1no_such_field") in {
        (f["code"], f["pointer"]) for f in findings
    }
    assert ("PRG-001", "/verification_required") in {(f["code"], f["pointer"]) for f in findings}

    rows = await scalar(database, "SELECT count(*) FROM programs")
    for bad in (
        {**body, "program_code": "lower_case"},
        {**body, "program_code": "OK_CODE", "market_code": "SGP"},
        {**body, "program_code": "OK_CODE", "title": "x" * 121},
        {**body, "program_code": "OK_CODE", "test_only": False},
    ):
        assert (await api.post(PROGRAMS, headers=staff(MKR_A), json=bad)).status_code == 422
    denied = await audits(database, "access.denied")
    for who in ("ops", CHK, "supervisor", "auditor"):
        r = await api.post(PROGRAMS, headers=staff(who), json={**body, "program_code": "OK_CODE"})
        assert r.status_code == 403
        assert r.json()["code"] == "PERMISSION_DENIED"
    assert await audits(database, "access.denied") == denied + 4
    # A maker scoped to another market cannot create in SG or see SG programs.
    r = await api.post(PROGRAMS, headers=staff(MKR_MY), json={**body, "program_code": "OK_CODE"})
    assert r.status_code == 404
    assert (await api.get(f"{PV}/{draft['version_id']}", headers=staff(MKR_MY))).status_code == 404
    assert check(await api.get(PROGRAMS, headers=staff(MKR_MY)), "listPrograms")["items"] == []
    assert await scalar(database, "SELECT count(*) FROM programs") == rows


# --- validation -----------------------------------------------------------------------------


async def test_defective_schema_blocks_submit(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-003, -026 (a): errors block Submit with the report; nothing is written."""
    draft = await cp03.draft_from_live(api, SFU)
    schema = copy.deepcopy(draft["input_schema"])
    props = schema["properties"]
    props["no_label"] = {"type": "string", "maxLength": 10}
    props["secret"] = {
        "type": "string",
        "title": "Secret",
        "maxLength": 10,
        "x-classification": "SENSITIVE_PII",
    }
    props["bounds"] = {
        "type": "integer",
        "title": "Bounds",
        "minimum": 9,
        "maximum": 1,
        "x-classification": "INTERNAL",
    }
    props["amount"] = {
        "type": "integer",
        "title": "Amount",
        "x-classification": "INTERNAL",
        "x-value-type": "decimal",
    }
    schema["required"] = [*schema["required"], "missing_field"]
    saved = await cp03.save(
        api, draft, {**cp03.with_field(draft, "x", cp03.OPTIONAL_FIELD), "input_schema": schema}
    )
    report = (await api.post(f"{PV}/{saved['version_id']}/validate", headers=staff(MKR_A))).json()
    found = {(f["code"], f["pointer"]) for f in report["findings"] if f["severity"] == "E"}
    assert ("PRG-002", "/properties/no_label") in found
    assert ("PRG-003", "/properties/secret/x-classification") in found
    assert ("PRG-004", "/properties/bounds/minimum") in found
    assert ("PRG-005", "/properties/amount/x-value-type") in found
    assert any(code == "PRG-004" and "/required/" in ptr for code, ptr in found)
    assert report["submittable"] is False

    counts = await governance_counts(database)
    r = await api.post(
        f"{PV}/{saved['version_id']}/submit",
        headers=staff(MKR_A),
        json={
            "expected_row_version": saved["row_version"],
            "change_note": "Should not pass",
            "acknowledged_warnings": await cp03.acks(api, PV, saved["version_id"]),
        },
    )
    problem = check(r, "submitProgramVersion")
    assert r.status_code == 409
    assert problem["code"] == "VALIDATION_BLOCKED"
    assert problem["validation_report"]["error_count"] == report["error_count"]
    assert await governance_counts(database) == counts
    after = await get(api, PV, saved["version_id"])
    assert after["state"] == "DRAFT"
    assert after["row_version"] == saved["row_version"]


async def test_compatibility_warnings_and_missing_rule_set(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-005 (a)-(e), AC-F004-007 (PRG-009)."""
    draft = await cp03.draft_from_live(api, SFU, carry=False)
    assert draft["bundled_rule_set"] is None
    schema = copy.deepcopy(draft["input_schema"])
    del schema["properties"]["campaign_code"]
    schema["required"].remove("campaign_code")
    request = schema["properties"]["service_request"]
    request["properties"]["category"]["enum"] = ["BILLING", "TECHNICAL"]
    request["properties"]["channel"]["x-classification"] = "INTERNAL"
    request["required"].append("channel")
    score = schema["properties"]["follow_up"]["properties"]["previous_score"]
    score.update({"type": "string", "maxLength": 3})
    del score["minimum"], score["maximum"]
    saved = await cp03.save(
        api, draft, {**cp03.with_field(draft, "x", cp03.OPTIONAL_FIELD), "input_schema": schema}
    )
    report = (await api.post(f"{PV}/{saved['version_id']}/validate", headers=staff(MKR_A))).json()
    changes = {
        (f["code"], f["params"].get("change")) for f in report["findings"] if f["severity"] == "W"
    }
    assert {
        ("PRG-007", "field_removed"),
        ("PRG-007", "type_changed"),
        ("PRG-007", "enum_narrowed"),
        ("PRG-007", "optional_to_required"),
        ("PRG-008", None),
    } <= changes
    assert ("PRG-009", "E") in {(f["code"], f["severity"]) for f in report["findings"]}
    r = await api.post(
        f"{PV}/{saved['version_id']}/submit",
        headers=staff(MKR_A),
        json={
            "expected_row_version": saved["row_version"],
            "change_note": "No rule set yet",
            "acknowledged_warnings": await cp03.acks(api, PV, saved["version_id"]),
        },
    )
    assert r.json()["code"] == "VALIDATION_BLOCKED"
    # With a rule set for the bundle the same draft can be submitted.
    r = await api.post(
        f"{PV}/{saved['version_id']}/rule-sets",
        headers=staff(MKR_A),
        json={"based_on_version_id": None},
    )
    assert r.status_code == 201, r.text
    check(r, "createRuleSetVersionDraft")
    pending = await cp03.submit(api, await get(api, PV, saved["version_id"]))
    assert pending["state"] == "PENDING_APPROVAL"
    review = (await api.get(f"{REVIEWS}/{pending['current_review_id']}", headers=staff(CHK))).json()
    acknowledged = {
        f["code"] for f in review["evidence"]["validation_report"]["findings"] if f["acknowledged"]
    }
    assert {"PRG-007", "PRG-008"} <= acknowledged


# --- state machine --------------------------------------------------------------------------


async def test_state_guards_rework_and_bundle_rules(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-035, -039, -064 (c): refused commands change nothing; rework is a new version."""
    draft = await cp03.draft_from_live(api, SFU)
    program = await cp03.program_by_code(api, SFU)
    again = await api.post(
        f"{PROGRAMS}/{program['program_id']}/versions",
        headers=staff(MKR_A),
        json={"based_on_version_id": None, "carry_forward_rules": False},
    )
    assert again.status_code == 409
    assert again.json()["code"] == "DRAFT_EXISTS"
    stale = await api.put(
        f"{PV}/{draft['version_id']}",
        headers=staff(MKR_B),
        json={**cp03.with_field(draft, "x", cp03.OPTIONAL_FIELD), "expected_row_version": 99},
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "VERSION_CONFLICT"
    version = {"expected_row_version": draft["row_version"]}
    for path, body in (
        ("approve", {**version, "expected_content_hash": "a" * 64}),
        ("publish", version),
        ("reject", {**version, "comment": "no"}),
        ("retire", {**version, "reason_code": "REPLACED"}),
    ):
        r = await api.post(f"{PV}/{draft['version_id']}/{path}", headers=staff(CHK), json=body)
        assert (r.status_code, r.json()["code"]) == (409, "INVALID_STATE_TRANSITION"), path
    # The bundled rule set moves only with its program version.
    rule_id = draft["bundled_rule_set"]["version_id"]
    rule = await get(api, RS, rule_id)
    for path, who, body in (
        (
            "submit",
            MKR_A,
            {
                **{"expected_row_version": rule["row_version"]},
                "change_note": "x",
                "acknowledged_warnings": [],
            },
        ),
        ("discard", MKR_A, {"expected_row_version": rule["row_version"]}),
        ("publish", CHK, {"expected_row_version": rule["row_version"]}),
    ):
        r = await api.post(f"{RS}/{rule_id}/{path}", headers=staff(who), json=body)
        assert (r.status_code, r.json()["code"]) == (409, "INVALID_STATE_TRANSITION"), path

    pending = await cp03.submit(api, draft)
    counts = await governance_counts(database)
    frozen = await api.put(
        f"{PV}/{pending['version_id']}",
        headers=staff(MKR_A),
        json={
            **cp03.with_field(draft, "x", cp03.OPTIONAL_FIELD),
            "expected_row_version": pending["row_version"],
        },
    )
    assert frozen.json()["code"] == "INVALID_STATE_TRANSITION"
    missing = await api.post(
        f"{PV}/{pending['version_id']}/reject",
        headers=staff(CHK),
        json={"expected_row_version": pending["row_version"]},
    )
    assert missing.status_code == 422
    assert await governance_counts(database) == counts

    rejected_r = await api.post(
        f"{PV}/{pending['version_id']}/reject",
        headers=staff(CHK),
        json={"expected_row_version": pending["row_version"], "comment": "Please rename the field"},
    )
    rejected = check(rejected_r, "rejectProgramVersion")
    assert rejected["state"] == "REJECTED"
    assert rejected["content_hash"] == pending["content_hash"]
    assert (await get(api, RS, rule_id))["state"] == "REJECTED"
    review = (
        await api.get(f"{REVIEWS}/{pending['current_review_id']}", headers=staff(MKR_A))
    ).json()
    assert review["decision"] == "REJECTED"
    assert review["decision_comment"] == "Please rename the field"
    assert await audits(database, "config.version.rejected") == 2
    for path in ("submit", "discard"):
        body = {
            "expected_row_version": rejected["row_version"],
            "change_note": "x",
            "acknowledged_warnings": [],
        }
        if path == "discard":
            body = {"expected_row_version": rejected["row_version"]}
        r = await api.post(f"{PV}/{rejected['version_id']}/{path}", headers=staff(MKR_A), json=body)
        assert r.json()["code"] == "INVALID_STATE_TRANSITION"

    # Rework: a new draft copied from the returned version, with a new number and new authorship.
    copy_r = await api.post(
        f"{PROGRAMS}/{program['program_id']}/versions",
        headers=staff(MKR_B),
        json={"based_on_version_id": rejected["version_id"], "carry_forward_rules": True},
    )
    assert copy_r.status_code == 201, copy_r.text
    rework = copy_r.json()
    assert rework["version_no"] == rejected["version_no"] + 1
    assert rework["state"] == "DRAFT"
    assert rework["input_schema"] == rejected["input_schema"]
    assert rework["based_on_version_id"] == rejected["version_id"]
    assert len(rework["authors"]) == 1
    assert rework["authors"] != rejected["authors"]

    # Cancel a submission (comment required) and discard a draft: both end ARCHIVED.
    resubmitted = await cp03.submit(api, rework, who=MKR_B)
    cancelled = await api.post(
        f"{PV}/{resubmitted['version_id']}/cancel-submission",
        headers=staff(MKR_B),
        json={"expected_row_version": resubmitted["row_version"], "comment": "Submitted too early"},
    )
    assert check(cancelled, "cancelProgramSubmission")["state"] == "ARCHIVED"
    third = await cp03.draft_from_live(api, SFU)
    discarded = await api.post(
        f"{PV}/{third['version_id']}/discard",
        headers=staff(MKR_A),
        json={"expected_row_version": third["row_version"]},
    )
    assert check(discarded, "discardProgramVersion")["state"] == "ARCHIVED"
    assert (await get(api, RS, third["bundled_rule_set"]["version_id"]))["state"] == "ARCHIVED"
    assert await audits(database, "config.version.submission_cancelled") == 2
    assert await audits(database, "config.version.discarded") == 2
    versions = check(
        await api.get(f"{PROGRAMS}/{program['program_id']}/versions", headers=staff("auditor")),
        "listProgramVersions",
    )
    assert [(v["version_no"], v["state"]) for v in versions["items"]] == [
        (4, "ARCHIVED"),
        (3, "ARCHIVED"),
        (2, "REJECTED"),
        (1, "ACTIVE"),
    ]


async def test_one_candidate_per_program_and_seeded_approved_version(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-035 (CANDIDATE_EXISTS), -041; the CP-02 seeded APPROVED version can be published."""
    program = await cp03.program_by_code(api, PSV)
    seeded = program["candidate_version"]
    assert seeded["state"] == "APPROVED"
    assert seeded["version_no"] == 2
    draft = await cp03.draft_from_live(api, PSV)
    r = await api.post(
        f"{PV}/{draft['version_id']}/submit",
        headers=staff(MKR_A),
        json={
            "expected_row_version": draft["row_version"],
            "change_note": "A second candidate",
            "acknowledged_warnings": await cp03.acks(api, PV, draft["version_id"]),
        },
    )
    assert (r.status_code, r.json()["code"]) == (409, "CANDIDATE_EXISTS")
    v2 = await get(api, PV, seeded["version_id"], CHK)
    first, second = await cp03.publish(api, v2), await cp03.publish(api, v2)
    assert first.status_code == 200, first.text
    assert second.json()["code"] in ("VERSION_CONFLICT", "INVALID_STATE_TRANSITION")
    assert (await get(api, PV, program["active_version"]["version_id"]))["state"] == "SUPERSEDED"
    # A live program version that sources still submit to cannot be retired.
    live = first.json()
    r = await api.post(
        f"{PV}/{live['version_id']}/retire",
        headers=staff(CHK),
        json={"expected_row_version": live["row_version"], "reason_code": "NO_LONGER_USED"},
    )
    assert (r.status_code, r.json()["code"]) == (409, "IN_USE")
    old = await get(api, PV, program["active_version"]["version_id"], CHK)
    r = await api.post(
        f"{PV}/{old['version_id']}/retire",
        headers=staff(CHK),
        json={"expected_row_version": old["row_version"], "reason_code": "REPLACED"},
    )
    assert check(r, "retireProgramVersion")["state"] == "ARCHIVED"
    assert await audits(database, "config.version.retired") == 1


# --- separation of duties, content binding --------------------------------------------------


async def test_no_author_can_approve_and_approval_is_bound_to_content(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-037, -038, -065."""
    draft = await cp03.draft_from_live(api, SFU)
    saved_b = await api.put(
        f"{PV}/{draft['version_id']}",
        headers=staff(MKR_B),
        json=cp03.with_field(draft, "contact_window", cp03.OPTIONAL_FIELD),
    )
    assert saved_b.status_code == 200
    assert len(saved_b.json()["authors"]) == 2
    # Fixture: the checker once saved the bundled rule set (group membership can change).
    checker_ref = await scalar(
        database,
        "SELECT 'principal:' || id::text FROM principals WHERE external_ref = 'synthetic:checker'",
    )
    async with database.unit_of_work() as s:
        await s.execute(
            text(
                "INSERT INTO configuration_version_authors "
                "(artefact_type, version_id, actor_ref, first_saved_at, last_saved_at) "
                "VALUES ('ASSIGNMENT_RULE_SET', :v, :a, now(), now())"
            ),
            {"v": draft["bundled_rule_set"]["version_id"], "a": checker_ref},
        )
    pending = await cp03.submit(api, saved_b.json(), who=MKR_B)
    inbox = check(await api.get(REVIEWS, headers=staff(CHK)), "listConfigurationReviews")
    assert [(i["artefact_type"], i["can_decide"]) for i in inbox["items"]] == [("PROGRAM", False)]
    denied = await audits(database, "access.denied")
    counts = await governance_counts(database)
    r = await cp03.approve(api, pending)
    assert (r.status_code, r.json()["code"]) == (409, "SOD_CONFLICT")
    assert await audits(database, "access.denied") == denied + 1
    assert await governance_counts(database) == counts
    assert (await get(api, PV, pending["version_id"]))["state"] == "PENDING_APPROVAL"

    # A version nobody in review authored: wrong or missing hash is refused, the shown one works.
    await api.post(
        f"{PV}/{pending['version_id']}/cancel-submission",
        headers=staff(MKR_B),
        json={"expected_row_version": pending["row_version"], "comment": "rework"},
    )
    other = await cp03.submit(api, await cp03.draft_from_live(api, SFU))
    wrong = await api.post(
        f"{PV}/{other['version_id']}/approve",
        headers=staff(CHK),
        json={"expected_row_version": other["row_version"], "expected_content_hash": "0" * 64},
    )
    assert (wrong.status_code, wrong.json()["code"]) == (409, "CONTENT_HASH_MISMATCH")
    omitted = await api.post(
        f"{PV}/{other['version_id']}/approve",
        headers=staff(CHK),
        json={"expected_row_version": other["row_version"]},
    )
    assert omitted.status_code == 422
    assert (await cp03.approve(api, other)).status_code == 200


async def test_personas_and_machine_tokens(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-044 (programs and rule sets)."""
    draft = await cp03.draft_from_live(api, SFU)
    vid = draft["version_id"]
    save = cp03.with_field(draft, "contact_window", cp03.OPTIONAL_FIELD)
    for who in ("ops", CHK, "supervisor", "auditor", "platform-admin"):
        assert (await api.put(f"{PV}/{vid}", headers=staff(who), json=save)).status_code == 403
    assert (await api.put(f"{PV}/{vid}", headers=staff(MKR_MY), json=save)).status_code == 404
    machine = await api.get(f"{PV}/{vid}", headers=cp02.source_a())
    assert (machine.status_code, machine.json()["code"]) == (403, "CREDENTIAL_TYPE_NOT_PERMITTED")
    for who in ("ops", "supervisor", "auditor", CHK):
        assert (await api.get(f"{PV}/{vid}", headers=staff(who))).status_code == 200
    assert (await api.get(f"{PV}/{vid}", headers=staff("platform-admin"))).status_code == 403
    assert (await api.get(REVIEWS, headers=staff("platform-admin"))).status_code == 403
    pending = await cp03.submit(api, draft)
    for who in (MKR_A, MKR_B, "ops", "supervisor", "auditor"):
        assert (await cp03.approve(api, pending, who=who)).status_code == 403
        r = await api.post(
            f"{PV}/{vid}/publish",
            headers=staff(who),
            json={"expected_row_version": pending["row_version"]},
        )
        assert r.status_code == 403
    assert (await get(api, PV, vid))["state"] == "PENDING_APPROVAL"


# --- atomicity ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "point", ["after_freeze", "after_evidence", "after_first_event", "after_member"]
)
async def test_submit_is_atomic_under_faults(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any], point: str
) -> None:
    """AC-F004-063 (a)-(c), -064 (b): a fault anywhere inside Submit commits nothing."""
    draft = await cp03.draft_from_live(api, SFU)
    command = {
        "expected_row_version": draft["row_version"],
        "change_note": "Fault injection",
        "acknowledged_warnings": await cp03.acks(api, PV, draft["version_id"]),
    }
    counts = await governance_counts(database)
    audit_rows = await scalar(database, "SELECT count(*) FROM audit_events")

    def hook(name: str) -> None:
        if name == point:
            raise RuntimeError("injected fault")

    faults.install(api.app.state.settings, hook)  # type: ignore[attr-defined]
    try:
        r = await api.post(f"{PV}/{draft['version_id']}/submit", headers=staff(MKR_A), json=command)
    finally:
        faults.install(api.app.state.settings, None)  # type: ignore[attr-defined]
    assert r.status_code == 500
    after = await get(api, PV, draft["version_id"])
    assert (after["state"], after["row_version"], after["content_hash"]) == (
        "DRAFT",
        draft["row_version"],
        None,
    )
    assert (await get(api, RS, draft["bundled_rule_set"]["version_id"]))["state"] == "DRAFT"
    assert await governance_counts(database) == counts
    assert await scalar(database, "SELECT count(*) FROM audit_events") == audit_rows
    assert (
        await api.post(f"{PV}/{draft['version_id']}/submit", headers=staff(MKR_A), json=command)
    ).status_code == 200


@pytest.mark.parametrize("command", ["approve", "publish"])
async def test_bundle_decisions_are_atomic_under_faults(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any], command: str
) -> None:
    """AC-F004-045 (faults), -064 (b): neither member is approved or live alone."""
    version = await cp03.submit(api, await cp03.draft_from_live(api, SFU))
    if command == "publish":
        version = (await cp03.approve(api, version)).json()
    run = cp03.approve if command == "approve" else cp03.publish
    state = version["state"]

    def hook(name: str) -> None:
        if name == "after_member":
            raise RuntimeError("injected fault")

    faults.install(api.app.state.settings, hook)  # type: ignore[attr-defined]
    try:
        r = await run(api, version)
    finally:
        faults.install(api.app.state.settings, None)  # type: ignore[attr-defined]
    assert r.status_code == 500
    assert (await get(api, PV, version["version_id"]))["state"] == state
    assert (await get(api, RS, version["bundled_rule_set"]["version_id"]))["state"] == state
    assert (await run(api, version)).status_code == 200


# --- history, differences, inbox, limits ----------------------------------------------------


async def test_history_differences_inbox_and_scope(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-027/-028 (program versions), -040, -066 (scope), -067 (hash reproducible)."""
    live = await cp03.released(api)
    program = await cp03.program_by_code(api, SFU)
    versions = (
        await api.get(f"{PROGRAMS}/{program['program_id']}/versions", headers=staff(CHK))
    ).json()["items"]
    v1 = next(v for v in versions if v["version_no"] == 1)
    forward = check(
        await api.get(
            f"{PV}/{live['version_id']}/diff?against={v1['version_id']}", headers=staff(CHK)
        ),
        "getProgramVersionDiff",
    )
    assert forward["summary"] == {"added": 1, "changed": 0, "removed": 0}
    entry = forward["entries"][0]
    assert (entry["document"], entry["pointer"], entry["change"]) == (
        "input_schema",
        "/properties/contact_window",
        "ADDED",
    )
    assert entry["label"] == "Preferred contact window"
    assert "before" not in entry
    reverse = (
        await api.get(
            f"{PV}/{v1['version_id']}/diff?against={live['version_id']}", headers=staff(CHK)
        )
    ).json()
    assert reverse["summary"] == {"added": 0, "changed": 0, "removed": 1}
    same = (
        await api.get(
            f"{PV}/{live['version_id']}/diff?against={live['version_id']}", headers=staff(CHK)
        )
    ).json()
    assert same["entries"] == []
    other = (await cp03.program_by_code(api, PSV))["active_version"]["version_id"]
    cross = await api.get(f"{PV}/{live['version_id']}/diff?against={other}", headers=staff(CHK))
    assert cross.status_code == 422

    # Content hashes are reproducible from the stored documents.
    from callbacksurvey.modules.configuration import lifecycle

    async with database.session() as s:
        org = await scalar(database, "SELECT organisation_id FROM programs LIMIT 1")
        import uuid

        loc = await lifecycle.locate(s, org, "PROGRAM", uuid.UUID(live["version_id"]))
        assert loc is not None
        assert lifecycle.content_hash(loc) == live["content_hash"]

    inbox = check(
        await api.get(f"{REVIEWS}?decision=APPROVED", headers=staff(CHK)),
        "listConfigurationReviews",
    )
    assert len(inbox["items"]) == 1
    assert inbox["items"][0]["state"] == "ACTIVE"
    assert (
        check(
            await api.get(f"{REVIEWS}?decision=PENDING", headers=staff(CHK)),
            "listConfigurationReviews",
        )["items"]
        == []
    )
    # A maker scoped to one program sees nothing of another program, with no count leak.
    await cp03.grant(database, api.app.state.settings, "maker-psv", "SURVEY_MAKER", ("SG",), (PSV,))  # type: ignore[attr-defined]
    assert (await api.get(REVIEWS, headers=staff("maker-psv"))).json() == {
        "items": [],
        "next_cursor": None,
    }
    review_id = inbox["items"][0]["review_id"]
    assert (await api.get(f"{REVIEWS}/{review_id}", headers=staff("maker-psv"))).status_code == 404
    assert (
        await api.get(f"{PV}/{live['version_id']}", headers=staff("maker-psv"))
    ).status_code == 404
    listed = (await api.get(PROGRAMS, headers=staff("maker-psv"))).json()["items"]
    assert [p["program_code"] for p in listed] == [PSV]
    # Evidence and submission columns are immutable in the database.
    async with database.session() as s:
        with pytest.raises(Exception, match="CONFIG_REVIEW_IMMUTABLE"):
            await s.execute(text("UPDATE configuration_reviews SET evidence = '{}'::jsonb"))


async def test_draft_document_size_limit(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-084: 512 KiB per draft save, for programs and rule sets."""
    draft = await cp03.draft_from_live(api, SFU)
    body = cp03.with_field(draft, "contact_window", cp03.OPTIONAL_FIELD)
    padded = {
        **body,
        "program_document": {"derived_facts": [], "context_notes": "x" * (520 * 1024)},
    }
    r = await api.put(f"{PV}/{draft['version_id']}", headers=staff(MKR_A), json=padded)
    assert (r.status_code, r.json()["code"]) == (413, "PAYLOAD_TOO_LARGE")
    assert "xxxx" not in r.text
    assert (await get(api, PV, draft["version_id"]))["row_version"] == draft["row_version"]
    under = {**body, "program_document": {"derived_facts": [], "owner_unit": "y" * 100}}
    assert (
        await api.put(f"{PV}/{draft['version_id']}", headers=staff(MKR_A), json=under)
    ).status_code == 200
    rule = await get(api, RS, draft["bundled_rule_set"]["version_id"])
    big = {
        "expected_row_version": rule["row_version"],
        "rule_document": {
            "allowed_survey_codes": [],
            "default_survey_code": None,
            "pad": "z" * (520 * 1024),
        },
        "test_scenarios": [],
    }
    r = await api.put(f"{RS}/{rule['version_id']}", headers=staff(MKR_A), json=big)
    assert r.status_code == 413

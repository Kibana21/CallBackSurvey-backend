"""Covers (API level; modules, conversation styles and surveys) AC-F004-009, -010, -014, -015,
-016, -017, -024, -026, -027, -028, -033, -034, -035, -039, -040, -042, -044, -046, -053, -056,
-057, -058, -061, -063, -067, -084; AC-F005-012 (compatibility part, version-1 rule documents);
the CP-03 fixture set and the seeded program version. TC ids as the criteria.

Every response is validated against the contract schema for its operation and status."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from callbacksurvey.modules.configuration import faults
from callbacksurvey.modules.configuration.schema import sha256_jcs
from tests.support import cp02, cp03, m2
from tests.support.cp02 import staff
from tests.support.cp03 import CHK, MKR_A, MKR_B, MKR_MY, PV, REVIEWS, RS, check
from tests.support.m2 import CPV, MODULES, MV, SURVEYS, SV, inline, question

pytestmark = pytest.mark.db
OUTCOMES = ("PASS", "REVIEW", "ESCALATE", "UNVERIFIABLE")
PSV, SFU = "POST_SALE_VERIFICATION", "SERVICE_FOLLOW_UP"
INTAKE = "/api/v1/callback-requests"
STRUCTURE_SQL = (
    "SELECT md5(string_agg(table_name || '.' || column_name || ':' || data_type, ',' "
    "ORDER BY table_name, ordinal_position)) FROM information_schema.columns "
    "WHERE table_schema = current_schema()"
)
REPLACEMENT: dict[str, Any] = {
    "customer": {"name": "Synthetic Test Customer"},
    "policy": {
        "policy_reference": "SYN-0001",
        "product_type": "ILP",
        "sales_channel": "NFTF",
        "premium": {"amount": "250.00", "currency": "SGD", "payment_frequency": "MONTHLY"},
        "purchase_date": "2026-11-20",
        "is_replacement": True,
        "riders": [],
    },
    "selected_client": False,
}
ANSWERS: dict[str, Any] = {
    "opening.good_time": True,
    "verification.full_name": "synthetic test customer",
    "purchase.purchase_confirmed": True,
    "purchase.payment_recall": "MONTHLY",
    "purchase.bought_for": "SELF",
    "understanding.features_explained": True,
    "understanding.risk_understanding": "UNDERSTOOD",
    "replacement.replaced_existing": True,
    "replacement.downsides_explained": "IN_WRITING",
    "replacement.documents_received": ["COMPARISON"],
    "conclusion.anything_else": "Nothing else, thank you.",
}


@pytest.fixture
async def world(api: httpx.AsyncClient, database: Database) -> dict[str, Any]:
    return await m2.world(api, database)


async def scalar(database: Database, sql: str, **params: Any) -> Any:
    async with database.session() as s:
        return await s.scalar(text(sql), params)


async def audits(database: Database, action: str) -> int:
    return int(
        await scalar(database, "SELECT count(*) FROM audit_events WHERE action = :a", a=action)
    )


def survey_doc(*sections: dict[str, Any], profile: str = "STANDARD_CALLBACK") -> dict[str, Any]:
    return {
        "definition_schema_version": 2,
        "metadata": {"title": "Synthetic test survey"},
        "test_only": True,
        "profile": {"profile_code": profile, "version_no": 1},
        "sections": [
            {"alias": "verification", "module": {"module_code": "GEN_IDENTITY", "version_no": 1}},
            *sections,
        ],
        "variable_exposure": {},
        "evaluation": {
            "instructions": [],
            "indicator_tags": [],
            "outcome_definitions": dict.fromkeys(OUTCOMES, ""),
        },
    }


async def new_survey(
    api: httpx.AsyncClient, code: str, *sections: dict[str, Any], program: str = PSV
) -> dict[str, Any]:
    draft = await m2.create(api, "survey", code, f"Survey {code}")
    reference = await m2.program_version_id(api, program)
    return await m2.save(
        api, "survey", draft, survey_doc(*sections), reference_program_version_id=reference
    )


# --- the fixture set ------------------------------------------------------------------------


async def test_fixture_set_is_loaded_through_the_lifecycle(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """Preconditions of F004; AC-F004-014, -033, -034, -040, -070; M1 correction (seeded v2)."""
    assert world["fixture_counts"] == {
        "program_versions_published": 1,
        "profiles": 2,
        "modules": 8,
        "surveys": 3,
        "revised": 0,
        "rule_sets": 0,
        "drafts_set_aside": 0,
    }
    modules = check(await api.get(MODULES, headers=staff(MKR_A)), "listModules")["items"]
    assert {m["module_code"]: (m["kind"], m["active_version"]["version_no"]) for m in modules} == {
        "GEN_OPENING": ("OPENING", 1),
        "GEN_IDENTITY": ("IDENTITY", 1),
        "PURCHASE_CONFIRMATION": ("STANDARD", 1),
        "PRODUCT_UNDERSTANDING": ("STANDARD", 1),
        "REPLACEMENT_DECLARATION": ("STANDARD", 1),
        "SERVICE_SATISFACTION": ("STANDARD", 1),
        "SERVICE_IDENTITY": ("IDENTITY", 1),
        "GEN_CONCLUSION": ("CONCLUSION", 1),
    }
    assert all(m["test_only"] and m["draft_version"] is None for m in modules)
    only = check(
        await api.get(MODULES, headers=staff(MKR_A), params={"kind": "IDENTITY"}), "listModules"
    )
    assert {m["module_code"] for m in only["items"]} == {"GEN_IDENTITY", "SERVICE_IDENTITY"}
    page = check(await api.get(MODULES, headers=staff(MKR_A), params={"limit": 3}), "listModules")
    assert len(page["items"]) == 3
    assert page["next_cursor"]
    assert "total" not in page
    surveys = check(await api.get(SURVEYS, headers=staff(MKR_A)), "listSurveys")["items"]
    live = {s["survey_code"]: s["active_version"] for s in surveys}
    assert set(live) == {"PSV_GENERAL", "PSV_ILP_NFTF", "SFU_STANDARD", "PSV_STANDARD"}

    # Where used: every survey version that pins the opening module, equal to the stored pins.
    opening = await m2.by_code(api, "module", "GEN_OPENING")
    usage = check(
        await api.get(
            f"{MV}/{opening['active_version']['version_id']}/usage", headers=staff(MKR_A)
        ),
        "listModuleUsage",
    )
    assert {(u["survey_code"], u["version_no"], u["alias"]) for u in usage["items"]} == {
        ("PSV_GENERAL", 1, "opening"),
        ("PSV_ILP_NFTF", 1, "opening"),
        ("SFU_STANDARD", 1, "opening"),
    }
    assert (
        await scalar(
            database,
            "SELECT count(*) FROM survey_module_refs WHERE module_version_id = :v",
            v=opening["active_version"]["version_id"],
        )
        == 3
    )
    style = await m2.by_code(api, "profile", "STANDARD_CALLBACK")
    used_by = check(
        await api.get(f"{CPV}/{style['active_version']['version_id']}/usage", headers=staff(MKR_A)),
        "listConversationProfileUsage",
    )
    assert {u["survey_code"] for u in used_by["items"]} == {"PSV_GENERAL", "PSV_ILP_NFTF"}

    # Every fixture version went through submit, approval by a different actor and publishing.
    assert await scalar(database, "SELECT count(*) FROM configuration_reviews") == 13
    assert (
        await scalar(
            database,
            "SELECT count(*) FROM configuration_reviews WHERE decision = 'APPROVED' "
            "AND submitted_by = 'system:fixture-maker' AND decided_by = 'system:fixture-checker' "
            "AND (evidence->>'test_only')::boolean",
        )
        == 13
    )
    assert await audits(database, "config.version.submitted") == 13
    # The seeded approved program version is live by the ordinary Publish command: no review or
    # approval was invented for it, and the earlier version is replaced, not removed.
    program = await cp03.program_by_code(api, PSV)
    assert (program["active_version"]["version_no"], program["candidate_version"]) == (2, None)
    assert (
        await scalar(
            database,
            "SELECT count(*) FROM configuration_reviews r "
            "JOIN program_versions v ON v.id = r.version_id",
        )
        == 0
    )
    events = await scalar(
        database,
        "SELECT string_agg(command || ':' || actor_ref, ',' ORDER BY seq) "
        "FROM configuration_lifecycle_events e JOIN program_versions v ON v.id = e.version_id",
    )
    assert events == "PUBLISH:system:fixture-checker,SUPERSEDE:system:fixture-checker" or set(
        events.split(",")
    ) == {"PUBLISH:system:fixture-checker", "SUPERSEDE:system:fixture-checker"}
    # Both synthetic programs now support the normal authoring journey.
    for code in (PSV, SFU):
        draft = await cp03.draft_from_live(api, code)
        pending = await cp03.submit(api, draft)
        assert pending["state"] == "PENDING_APPROVAL"
    # The placeholder survey is untouched and still cannot be executed.
    placeholder = await m2.get_version(api, "survey", live["PSV_STANDARD"]["version_id"])
    assert (placeholder["executable"], placeholder["definition_hash"]) == (False, None)
    general = await m2.get_version(api, "survey", live["PSV_GENERAL"]["version_id"])
    assert (general["executable"], general["document_form"]) == (True, "RESOLVED")


# --- authoring ------------------------------------------------------------------------------


async def test_create_each_type_with_a_first_draft_and_no_second(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-009, -033, -044 (authoring part), -058 (starting content)."""
    module = await m2.create(api, "module", "NEW_MODULE", "New module", kind="STANDARD")
    style = await m2.create(api, "profile", "NEW_STYLE", "New style")
    survey = await m2.create(api, "survey", "NEW_SURVEY", "New survey")
    for version in (module, style, survey):
        assert (version["state"], version["version_no"], version["test_only"]) == ("DRAFT", 1, True)
    assert module["definition_document"] == {"kind": "STANDARD", "title": "New module", "steps": []}
    # A new style starts from working content: it validates as created.
    assert (await m2.validate(api, "profile", style["version_id"]))["error_count"] == 0
    # Two live styles in the market: the author chooses, nothing is preselected.
    assert "profile" not in survey["definition_document"]
    assert survey["definition_document"]["sections"] == []
    assert await audits(database, "config.artefact.created") == 13 + 3  # fixtures, then these
    for kind, base, id_name, version in (
        ("module", MODULES, "module_id", module),
        ("profile", m2.PROFILES, "profile_id", style),
        ("survey", SURVEYS, "survey_id", survey),
    ):
        r = await api.post(
            f"{base}/{version[id_name]}/versions",
            headers=staff(MKR_A),
            json={"based_on_version_id": None},
        )
        assert (r.status_code, r.json()["code"]) == (409, "DRAFT_EXISTS"), kind
    # Same code again, a bad code, a writable flag, a persona without the permission, a
    # maker of another market, a machine token.
    body = {"survey_code": "NEW_SURVEY", "market_code": "SG", "title": "Again"}
    assert (await api.post(SURVEYS, headers=staff(MKR_A), json=body)).status_code == 409
    assert (
        await api.post(SURVEYS, headers=staff(MKR_A), json={**body, "survey_code": "bad code"})
    ).status_code == 422
    r = await api.post(
        SURVEYS, headers=staff(MKR_A), json={**body, "survey_code": "X", "test_only": False}
    )
    assert r.status_code == 422
    for who in (CHK, "ops", "auditor"):
        r = await api.post(SURVEYS, headers=staff(who), json={**body, "survey_code": "OTHER"})
        assert r.status_code == 403, who
    r = await api.post(SURVEYS, headers=staff(MKR_MY), json={**body, "survey_code": "OTHER"})
    assert r.status_code == 404
    assert (await api.get(f"{SV}/{survey['version_id']}", headers=staff(MKR_MY))).status_code == 404
    assert (await api.get(SURVEYS, headers=staff("platform-admin"))).status_code == 403
    r = await api.post(SURVEYS, headers=cp02.source_a(), json={**body, "survey_code": "OTHER"})
    assert (r.status_code, r.json()["code"]) == (403, "CREDENTIAL_TYPE_NOT_PERMITTED")


async def test_single_live_style_is_preselected_with_its_verification_module(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-058 (a), (c), (d) and the override rules."""
    friendly = await m2.by_code(api, "profile", "FOLLOW_UP_FRIENDLY", CHK)
    live = await m2.get_version(api, "profile", friendly["active_version"]["version_id"], CHK)
    r = await api.post(
        f"{CPV}/{live['version_id']}/retire",
        headers=staff(CHK),
        json={"expected_row_version": live["row_version"], "reason_code": "SYNTHETIC_TEST_CLEANUP"},
    )
    assert check(r, "retireConversationProfileVersion")["state"] == "ARCHIVED"
    survey = await m2.create(api, "survey", "ONE_STYLE", "One style")
    document = survey["definition_document"]
    assert document["profile"] == {"profile_code": "STANDARD_CALLBACK", "version_no": 1}
    assert document["sections"] == [
        {"alias": "verification", "module": {"module_code": "GEN_IDENTITY", "version_no": 1}}
    ]
    # Starting from an existing survey copies its style and content, under the new identity.
    general = await m2.by_code(api, "survey", "PSV_GENERAL")
    r = await api.post(
        f"{SURVEYS}/{survey['survey_id']}/versions",
        headers=staff(MKR_A),
        json={"based_on_version_id": general["active_version"]["version_id"]},
    )
    assert (r.status_code, r.json()["code"]) == (409, "DRAFT_EXISTS")
    other = check(
        await api.post(
            SURVEYS,
            headers=staff(MKR_A),
            json={"survey_code": "FROM_EXISTING", "market_code": "SG", "title": "Copy"},
        ),
        "createSurvey",
    )
    first = await m2.get_version(api, "survey", other["draft_version"]["version_id"])
    discarded = await api.post(
        f"{SV}/{first['version_id']}/discard",
        headers=staff(MKR_A),
        json={"expected_row_version": first["row_version"]},
    )
    assert discarded.status_code == 200, discarded.text
    assert check(discarded, "discardSurveyVersion")["state"] == "ARCHIVED"
    copied = check(
        await api.post(
            f"{SURVEYS}/{other['survey_id']}/versions",
            headers=staff(MKR_A),
            json={"based_on_version_id": general["active_version"]["version_id"]},
        ),
        "createSurveyVersionDraft",
    )
    source = m2.example("survey.PSV_GENERAL.draft.json")
    assert copied["document_form"] == "AUTHORING"
    assert copied["definition_document"]["sections"] == source["sections"]
    assert copied["definition_document"]["profile"] == source["profile"]
    assert copied["definition_document"]["metadata"]["title"] == "Copy"
    assert copied["based_on_version_id"] is None  # another survey's history is not this one's
    assert "graph" not in copied["definition_document"]
    # Only greeting, purpose and closing can be overridden per survey.
    doc = m2.clone(copied["definition_document"])
    doc["profile"]["overrides"] = {"greeting": {"en": "Hello."}, "closing": {"en": "Goodbye."}}
    saved = await m2.save(api, "survey", copied, doc)
    assert saved["definition_document"]["profile"]["overrides"] == doc["profile"]["overrides"]
    doc["profile"]["overrides"]["persona"] = {"en": "Someone else"}
    report = await m2.checked(api, "survey", saved, doc)
    assert ("SUR-001", "/profile/overrides") in m2.found(report)


async def test_pins_are_exact_versions_and_only_published_ones(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-015, -017: no "latest"; a newer module version changes no survey."""
    draft = await new_survey(api, "PINS", inline("body", question("q")))
    doc = draft["definition_document"]

    async def report(module: dict[str, Any] | None, profile: dict[str, Any] | None = None) -> Any:
        changed = m2.clone(doc)
        if module is not None:
            changed["sections"][0]["module"] = module
        if profile is not None:
            changed["profile"] = profile
        return await m2.checked(api, "survey", draft, changed)

    assert (await report(None))["error_count"] == 0
    missing = await report({"module_code": "NO_SUCH_MODULE", "version_no": 1})
    assert ("SUR-003", "/sections/0/module") in m2.found(missing)
    assert "SUR-003" in m2.codes(await report({"module_code": "GEN_IDENTITY", "version_no": 9}))
    assert "SUR-001" in m2.codes(await report({"module_code": "GEN_IDENTITY"}))  # no "latest"
    assert ("SUR-003", "/profile") in m2.found(
        await report(None, {"profile_code": "NO_SUCH_STYLE", "version_no": 1})
    )
    # A draft, a submitted, an approved and a returned module version cannot be pinned.
    new = await m2.new_draft(api, "module", "GEN_IDENTITY")
    pin = {"module_code": "GEN_IDENTITY", "version_no": new["version_no"]}
    assert "SUR-003" in m2.codes(await report(pin))
    pending = await cp03.submit(api, new, base=MV)
    assert "SUR-003" in m2.codes(await report(pin))
    approved = (await cp03.approve(api, pending, base=MV)).json()
    assert "SUR-003" in m2.codes(await report(pin))

    # Publishing version 2 changes no survey: content, fingerprint and pins are as they were.
    before = await scalar(
        database,
        "SELECT md5(string_agg(v.id::text || v.definition_hash || v.definition_document::text, "
        "'|' ORDER BY v.id)) FROM survey_versions v WHERE v.definition_hash IS NOT NULL",
    )
    pins = await scalar(database, "SELECT count(*) FROM survey_module_refs")
    live = (await cp03.publish(api, approved, base=MV)).json()
    assert live["state"] == "ACTIVE"
    assert (
        await scalar(
            database,
            "SELECT md5(string_agg(v.id::text || v.definition_hash || v.definition_document::text, "
            "'|' ORDER BY v.id)) FROM survey_versions v WHERE v.definition_hash IS NOT NULL",
        )
        == before
    )
    assert await scalar(database, "SELECT count(*) FROM survey_module_refs") == pins
    # The draft still pinning version 1 is told a newer version exists; updating is explicit.
    old = await report({"module_code": "GEN_IDENTITY", "version_no": 1})
    assert ("SUR-004", "/sections/0/module") in m2.found(old, "W")
    current = await m2.get_version(api, "survey", draft["version_id"])
    assert [
        d["newer_version_available"] for d in current["dependencies"] if d["code"] == "GEN_IDENTITY"
    ] == [True]
    assert "SUR-004" not in m2.codes(await report(pin), "W")


async def test_submit_freezes_a_self_contained_survey(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-010, -016, -026, -034, -040, -046, -067: resolved copy, graph, contract, pins."""
    draft = await new_survey(
        api,
        "FROZEN",
        inline(
            "body",
            question(
                "recall", prompt={"en": "Did you buy on {{input:/policy/purchase_date|date_long}}?"}
            ),
            question(
                "more",
                required=False,
                on_decline="CONTINUE",
                applicable_if={"fact": "input:/policy/product_type", "op": "eq", "value": "ILP"},
            ),
        ),
    )
    assert draft["document_form"] == "AUTHORING"
    assert draft["reference_program_version_id"] is not None
    report = await m2.validate(api, "survey", draft["version_id"])
    assert (report["error_count"], report["warning_count"]) == (0, 0)
    assert report["path_summary"]["path_count"] == 2
    # No change note: refused. Errors: blocked with the report, nothing changes.
    r = await api.post(
        f"{SV}/{draft['version_id']}/submit",
        headers=staff(MKR_A),
        json={
            "expected_row_version": draft["row_version"],
            "change_note": "",
            "acknowledged_warnings": [],
        },
    )
    assert r.status_code == 422
    pending = await cp03.submit(api, draft, base=SV)
    frozen = check(
        await api.get(f"{SV}/{pending['version_id']}", headers=staff(MKR_A)), "getSurveyVersion"
    )
    assert (frozen["state"], frozen["document_form"]) == ("PENDING_APPROVAL", "RESOLVED")
    document = frozen["definition_document"]
    identity = await m2.by_code(api, "module", "GEN_IDENTITY")
    module = await m2.get_version(api, "module", identity["active_version"]["version_id"])
    resolved = document["sections"][0]["resolved"]
    assert resolved == {
        "content_hash": module["content_hash"],
        "definition": module["definition_document"],
    }
    style = await m2.by_code(api, "profile", "STANDARD_CALLBACK")
    profile = await m2.get_version(api, "profile", style["active_version"]["version_id"])
    assert document["profile"]["resolved"] == {
        "content_hash": profile["content_hash"],
        "definition": profile["definition_document"],
    }
    assert frozen["definition_hash"] == sha256_jcs(document)
    assert document["graph"]["compiler_version"]
    # Exactly the fields read or spoken; the drafting reference is gone from the frozen version.
    assert {c["fact"] for c in frozen["input_contract"]} == {
        "input:/customer/name",
        "input:/policy/purchase_date",
        "input:/policy/product_type",
    }
    assert {c["fact"]: c["enum"] for c in frozen["input_contract"]}[
        "input:/policy/product_type"
    ] == ["ILP"]
    assert frozen["reference_program_version_id"] is None
    assert "reference_program_version_id" not in document
    rows = await scalar(
        database,
        "SELECT string_agg(position || ':' || alias || ':' || (module_version_id IS NOT NULL), ',' "
        "ORDER BY position) FROM survey_module_refs WHERE survey_version_id = :v",
        v=frozen["version_id"],
    )
    assert rows == "0:verification:true,1:body:false"
    # Evidence: dependencies with fingerprints, path summary, the flag; events share one commit.
    review = check(
        await api.get(f"{REVIEWS}/{frozen['current_review_id']}", headers=staff(CHK)),
        "getConfigurationReview",
    )
    evidence = review["evidence"]
    assert (review["artefact_type"], review["code"], review["can_decide"]) == (
        "SURVEY",
        "FROZEN",
        True,
    )
    assert {(d["code"], d["version_no"]) for d in evidence["dependencies"]} == {
        ("GEN_IDENTITY", 1),
        ("STANDARD_CALLBACK", 1),
    }
    assert evidence["path_summary"] == report["path_summary"]
    assert evidence["test_only"] is True
    assert evidence["content_hash"] == frozen["content_hash"]
    assert (
        await scalar(
            database,
            "SELECT count(DISTINCT xmin::text) FROM configuration_lifecycle_events "
            "WHERE version_id = :v AND command IN ('FREEZE', 'SUBMIT')",
            v=frozen["version_id"],
        )
        == 1
    )
    # Frozen content cannot be saved; the stored graph is what the graph operation returns.
    r = await api.put(
        f"{SV}/{frozen['version_id']}",
        headers=staff(MKR_A),
        json=m2.save_body("survey", frozen, survey_doc()),
    )
    assert (r.status_code, r.json()["code"]) == (409, "INVALID_STATE_TRANSITION")
    graph = check(
        await api.get(f"{SV}/{frozen['version_id']}/graph", headers=staff(MKR_A)), "getSurveyGraph"
    )
    assert graph["stored"] is True
    assert [n["node_id"] for n in graph["nodes"]] == [n["id"] for n in document["graph"]["nodes"]]
    assert len(graph["edges"]) == len(document["graph"]["edges"])
    # Approve (not the author), publish; the review shows the maker cannot decide.
    r = await cp03.approve(api, pending, base=SV, who=MKR_A)
    assert r.status_code == 403
    approved = await cp03.approve(api, pending, base=SV)
    live = check(await cp03.publish(api, approved.json(), base=SV), "publishSurveyVersion")
    assert (live["state"], live["executable"]) == ("ACTIVE", True)
    # Thirteen fixture versions, the seeded program version made live, and this survey.
    for action, expected in (("submitted", 14), ("approved", 14), ("published", 15)):
        assert await audits(database, f"config.version.{action}") == expected, action
    detail = await scalar(
        database,
        "SELECT details::text FROM audit_events WHERE action = 'config.version.submitted' "
        "AND entity_ref = :v",
        v=frozen["version_id"],
    )
    assert "Did you buy" not in detail
    assert "FROZEN" in detail
    # Reproducible: the stored fingerprints equal a fresh computation for every frozen survey.
    async with database.session() as s:
        rows2 = (
            await s.execute(
                text(
                    "SELECT definition_document, definition_hash FROM survey_versions "
                    "WHERE definition_hash IS NOT NULL"
                )
            )
        ).all()
    assert len(rows2) == 4
    assert all(sha256_jcs(doc) == digest for doc, digest in rows2)


async def test_blocked_submissions_change_nothing(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-026 (a), (b), -035, -039, -063: errors, unaccepted warnings, faults, rework."""
    invalid = await new_survey(
        api,
        "BLOCKED",
        inline(
            "body",
            question("first", routes=[{"when": {"always": True}, "go_to": {"special": "HANDOFF"}}]),
            question("never", required=False, on_decline="CONTINUE"),
        ),
    )
    counts = await scalar(database, "SELECT count(*) FROM configuration_reviews")
    r = await api.post(
        f"{SV}/{invalid['version_id']}/submit",
        headers=staff(MKR_A),
        json={
            "expected_row_version": invalid["row_version"],
            "change_note": "x",
            "acknowledged_warnings": [],
        },
    )
    body = check(r, "submitSurveyVersion")
    assert (r.status_code, body["code"]) == (409, "VALIDATION_BLOCKED")
    assert "SUR-011" in {f["code"] for f in body["validation_report"]["findings"]}
    after = await m2.get_version(api, "survey", invalid["version_id"])
    assert (after["state"], after["row_version"]) == ("DRAFT", invalid["row_version"])
    assert await scalar(database, "SELECT count(*) FROM configuration_reviews") == counts

    warned = await m2.save(
        api,
        "survey",
        after,
        survey_doc(inline("body", question("q", on_decline="CONTINUE"))),
    )
    r = await api.post(
        f"{SV}/{warned['version_id']}/submit",
        headers=staff(MKR_A),
        json={
            "expected_row_version": warned["row_version"],
            "change_note": "x",
            "acknowledged_warnings": [],
        },
    )
    assert (r.status_code, r.json()["code"]) == (409, "WARNINGS_NOT_ACKNOWLEDGED")
    # A fault inside Submit commits nothing; a retry then succeeds once.
    settings = api.app.state.settings  # type: ignore[attr-defined]
    for point in ("after_freeze", "after_evidence"):

        def boom(name: str, at: str = point) -> None:
            if name == at:
                raise RuntimeError("synthetic fault")

        faults.install(settings, boom)
        try:
            r = await api.post(
                f"{SV}/{warned['version_id']}/submit",
                headers=staff(MKR_A),
                json={
                    "expected_row_version": warned["row_version"],
                    "change_note": "x",
                    "acknowledged_warnings": await cp03.acks(api, SV, warned["version_id"]),
                },
            )
        finally:
            faults.install(settings, None)
        assert r.status_code in (500, 503), point
        same = await m2.get_version(api, "survey", warned["version_id"])
        assert (same["state"], same["row_version"], same["document_form"]) == (
            "DRAFT",
            warned["row_version"],
            "AUTHORING",
        )
        assert await scalar(database, "SELECT count(*) FROM configuration_reviews") == counts
    pending = await cp03.submit(api, warned, base=SV)
    review = (await api.get(f"{REVIEWS}/{pending['current_review_id']}", headers=staff(CHK))).json()
    assert [
        (f["code"], f["acknowledged"])
        for f in review["evidence"]["validation_report"]["findings"]
        if f["severity"] == "W"
    ] == [("SUR-024", True)]
    # A second candidate is refused; the checker returns it; rework is a new version.
    survey = await m2.by_code(api, "survey", "BLOCKED")
    r = await api.post(
        f"{SV}/{pending['version_id']}/reject",
        headers=staff(CHK),
        json={"expected_row_version": pending["row_version"], "comment": "Please add guidance"},
    )
    returned = check(r, "rejectSurveyVersion")
    assert returned["state"] == "REJECTED"
    r = await api.put(
        f"{SV}/{returned['version_id']}",
        headers=staff(MKR_A),
        json=m2.save_body("survey", returned, survey_doc()),
    )
    assert (r.status_code, r.json()["code"]) == (409, "INVALID_STATE_TRANSITION")
    again = check(
        await api.post(
            f"{SURVEYS}/{survey['survey_id']}/versions",
            headers=staff(MKR_B),
            json={"based_on_version_id": returned["version_id"]},
        ),
        "createSurveyVersionDraft",
    )
    assert (again["version_no"], again["state"], again["authors"]) == (2, "DRAFT", again["authors"])
    assert len(again["authors"]) == 1
    assert again["document_form"] == "AUTHORING"
    assert again["definition_document"]["sections"] == warned["definition_document"]["sections"]
    assert "resolved" not in again["definition_document"]["sections"][0]
    # The invariant: nothing submitted, approved or live carries an error in its report.
    assert (
        await scalar(
            database,
            "SELECT count(*) FROM configuration_reviews "
            "WHERE (evidence->'validation_report'->>'error_count')::int > 0",
        )
        == 0
    )


async def test_modules_and_styles_follow_the_same_lifecycle(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-027, -034, -039, -042 (retire), -044, -084 for modules and conversation styles."""
    for kind, base, code in (
        ("module", MV, "SERVICE_SATISFACTION"),
        ("profile", CPV, "FOLLOW_UP_FRIENDLY"),
    ):
        name = m2.TYPES[kind][2]
        draft = await m2.new_draft(api, kind, code)
        assert (draft["version_no"], draft["state"]) == (2, "DRAFT")
        doc = m2.clone(draft["definition_document"])
        doc["description"] = "Changed in a test"
        saved = await m2.save(api, kind, draft, doc)
        # Stale version and a second maker: optimistic locking, both makers become authors.
        r = await api.put(
            f"{base}/{draft['version_id']}",
            headers=staff(MKR_B),
            json=m2.save_body(kind, draft, doc),
        )
        assert (r.status_code, r.json()["code"]) == (409, "VERSION_CONFLICT")
        saved = await m2.save(api, kind, saved, doc, who=MKR_B)
        assert len(saved["authors"]) == 2
        # 512 KiB limit, one constant for every type: refused without echo; nothing changes.
        huge = {**doc, "description": "x" * 1000, "padding": "y" * (513 * 1024)}
        r = await api.put(
            f"{base}/{draft['version_id']}",
            headers=staff(MKR_A),
            json=m2.save_body(kind, saved, huge),
        )
        assert r.status_code == 413
        assert "yyyy" not in r.text
        pending = await cp03.submit(api, saved, base=base, who=MKR_B)
        for author in (MKR_A, MKR_B):
            assert (await cp03.approve(api, pending, base=base, who=author)).status_code == 403
        approved = await cp03.approve(api, pending, base=base)
        published = check(
            await cp03.publish(api, approved.json(), base=base), f"publish{name}Version"
        )
        assert published["state"] == "ACTIVE"
        artefact = await m2.by_code(api, kind, code)
        versions = check(
            await api.get(
                f"{m2.TYPES[kind][0]}/{artefact[m2.TYPES[kind][3]]}/versions",
                headers=staff("auditor"),
            ),
            f"list{name}Versions",
        )
        assert [(v["version_no"], v["state"]) for v in versions["items"]] == [
            (2, "ACTIVE"),
            (1, "SUPERSEDED"),
        ]
        events = check(
            await api.get(f"{base}/{published['version_id']}/lifecycle-events", headers=staff(CHK)),
            f"list{name}VersionLifecycleEvents",
        )
        assert [e["command"] for e in events["items"]] == [
            "CREATE",
            "FREEZE",
            "SUBMIT",
            "APPROVE",
            "PUBLISH",
        ]
        diff = check(
            await api.get(
                f"{base}/{published['version_id']}/diff",
                headers=staff(CHK),
                params={"against": versions["items"][1]["version_id"]},
            ),
            f"get{name}VersionDiff",
        )
        assert sum(diff["summary"].values()) == 1
        assert diff["entries"][0]["pointer"] == "/description"
        assert diff["entries"][0]["after"] == "Changed in a test"
        # Retiring a live module or style is allowed: it only stops new pins. Surveys that
        # already pin the older version are unchanged.
        r = await api.post(
            f"{base}/{published['version_id']}/retire",
            headers=staff(CHK),
            json={
                "expected_row_version": published["row_version"],
                "reason_code": "NO_LONGER_USED",
            },
        )
        assert check(r, f"retire{name}Version")["state"] == "ARCHIVED"
    sfu = await m2.by_code(api, "survey", "SFU_STANDARD")
    still = await m2.get_version(api, "survey", sfu["active_version"]["version_id"])
    assert still["state"] == "ACTIVE"
    assert still["executable"] is True
    assert await audits(database, "config.version.retired") == 2


async def test_differences_between_survey_versions(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-028, -060: changed wording, an added question, a removed route, a changed pin."""
    identity = await m2.release(api, "module", await m2.new_draft(api, "module", "GEN_IDENTITY"))
    assert identity["version_no"] == 2
    first = await new_survey(
        api,
        "DIFFS",
        inline(
            "body",
            question(
                "kept",
                routes=[
                    {
                        "when": {"fact": "answer:kept", "op": "is_false"},
                        "go_to": {"special": "HANDOFF"},
                        "label": "No",
                    }
                ],
            ),
        ),
    )
    v1 = await m2.release(api, "survey", first)
    survey = await m2.by_code(api, "survey", "DIFFS")
    draft = check(
        await api.post(
            f"{SURVEYS}/{survey['survey_id']}/versions",
            headers=staff(MKR_A),
            json={"based_on_version_id": v1["version_id"]},
        ),
        "createSurveyVersionDraft",
    )
    assert draft["based_on_version_id"] == v1["version_id"]
    doc = m2.clone(draft["definition_document"])
    # Question names and answer definitions of the published version are unchanged in the copy.
    assert doc["sections"][1]["inline"]["steps"][0]["key"] == "kept"
    doc["sections"][0]["module"]["version_no"] = 2
    body = doc["sections"][1]["inline"]["steps"]
    body[0]["prompt"] = {"en": "A changed question?"}
    del body[0]["routes"]
    body.append(question("added", required=False, on_decline="CONTINUE"))
    reference = await m2.program_version_id(api, PSV)
    v2 = await m2.save(api, "survey", draft, doc, reference_program_version_id=reference)
    diff = check(
        await api.get(f"{SV}/{v2['version_id']}/diff", headers=staff(MKR_A)), "getSurveyVersionDiff"
    )
    assert diff["against_version_id"] == v1["version_id"]
    assert diff["summary"] == {"added": 1, "changed": 3, "removed": 1}, [
        (e["change"], e["pointer"]) for e in diff["entries"]
    ]
    by_pointer = {e["pointer"]: e for e in diff["entries"]}
    assert by_pointer["/sections/body/inline/steps/added"]["change"] == "ADDED"
    assert by_pointer["/sections/body/inline/steps/kept/routes"]["change"] == "REMOVED"
    assert (
        by_pointer["/sections/body/inline/steps/kept/prompt/en"]["after"] == "A changed question?"
    )
    assert (
        by_pointer["/sections/verification/module/version_no"]["before"],
        by_pointer["/sections/verification/module/version_no"]["after"],
    ) == (1, 2)
    assert "/sections/verification/module/content_hash" in by_pointer
    reverse = check(
        await api.get(
            f"{SV}/{v1['version_id']}/diff",
            headers=staff(MKR_A),
            params={"against": v2["version_id"]},
        ),
        "getSurveyVersionDiff",
    )
    assert reverse["summary"] == {"added": 1, "changed": 3, "removed": 1}
    same = (
        await api.get(
            f"{SV}/{v1['version_id']}/diff",
            headers=staff(MKR_A),
            params={"against": v1["version_id"]},
        )
    ).json()
    assert same["entries"] == []
    other = await m2.by_code(api, "survey", "PSV_GENERAL")
    r = await api.get(
        f"{SV}/{v1['version_id']}/diff",
        headers=staff(MKR_A),
        params={"against": other["active_version"]["version_id"]},
    )
    assert r.status_code == 422


# --- preview and routing picture ------------------------------------------------------------


async def test_preview_walks_the_conversation_and_stores_nothing(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-024, -056, -069, -086: replacement and non-replacement customers."""
    general = await m2.by_code(api, "survey", "PSV_GENERAL")
    version_id = general["active_version"]["version_id"]
    program = await m2.program_version_id(api, PSV)
    before = await cp02.row_counts(database)
    audit_rows = await scalar(database, "SELECT count(*) FROM audit_events")

    async def preview(
        variables: Any, answers: Any = None, who: str = MKR_A, **over: Any
    ) -> httpx.Response:
        return await api.post(
            f"{SV}/{version_id}/preview",
            headers=staff(who),
            json={
                "program_version_id": program,
                "language": "en",
                "sample_variables": variables,
                "sample_answers": ANSWERS if answers is None else answers,
                **over,
            },
        )

    sentinel = {**REPLACEMENT, "customer": {"name": "SENTINEL-9b1e"}}
    sentinel["policy"] = {
        **REPLACEMENT["policy"],
        "premium": {**REPLACEMENT["policy"]["premium"], "payment_frequency": "ANNUAL"},
    }
    r = await preview(sentinel, identity_gate="PASSED")
    body = check(r, "previewSurvey")
    assert body["ended_at"] == "CONCLUSION"
    stages = [t["frame_stage"] for t in body["turns"]]
    assert stages[0] == "OPENING"
    assert stages[-1] == "CONCLUSION"
    assert stages.index("IDENTITY") < stages.index("BODY")
    texts = [t["text"] for t in body["turns"]]
    assert texts[0].startswith("Hello, this is the Callback Assistant")
    assert any("disclosure" in t for t in texts[:5])
    asked = [t["step_key"] for t in body["turns"] if t["step_key"]]
    assert asked == [
        "good_time",
        "full_name",
        "purchase_confirmed",
        "payment_recall",
        "bought_for",
        "features_explained",
        "risk_understanding",
        "replaced_existing",
        "downsides_explained",
        "documents_received",
        "anything_else",
    ]
    # The customer field is filled in only after verification; values checked privately are
    # never rendered anywhere in the response.
    recall = next(t for t in body["turns"] if t["step_key"] == "purchase_confirmed")
    assert "20 November 2026" in recall["text"]
    first_protected = texts.index(recall["text"])
    assert stages[first_protected] == "BODY"
    assert "SENTINEL-9b1e" not in r.text
    assert "ANNUAL" not in r.text.replace('"ANNUAL"', "")
    assert {s["step_key"]: s["reason"] for s in body["skipped"]} == {
        "understanding_note": "STEP_NOT_APPLICABLE",
        "switch_note": "STEP_NOT_APPLICABLE",
    }
    # A customer who did not replace anything: the module is skipped, with the reason.
    plain = {
        **REPLACEMENT,
        "policy": {**REPLACEMENT["policy"], "is_replacement": False, "product_type": "IP"},
    }
    body = check(await preview(plain, identity_gate="PASSED"), "previewSurvey")
    assert {
        "section_alias": "replacement",
        "step_key": None,
        "reason": "MODULE_NOT_APPLICABLE",
    } in body["skipped"]
    assert "replaced_existing" not in [t["step_key"] for t in body["turns"]]
    assert {
        "section_alias": "understanding",
        "step_key": "risk_understanding",
        "reason": "STEP_NOT_APPLICABLE",
    } in body["skipped"]
    # Verification is worked out privately from the sample answer when it is not assumed.
    body = check(await preview(REPLACEMENT), "previewSurvey")
    assert body["ended_at"] == "CONCLUSION"
    wrong = {**ANSWERS, "verification.full_name": "Somebody Else"}
    body = check(await preview(REPLACEMENT, wrong), "previewSurvey")
    assert body["ended_at"] == "END_UNVERIFIABLE"
    assert [t["step_key"] for t in body["turns"] if t["frame_stage"] == "BODY"] == []
    assert "Synthetic Test Customer" not in str(body)
    # Routes, declines and a missing answer.
    no_good_time = check(
        await preview(REPLACEMENT, {**ANSWERS, "opening.good_time": False}), "previewSurvey"
    )
    # Owner decision Q4-6 (CP-04 Milestone 1 closure, 2 Jan 2027): an opening answer that ends
    # the conversation is "not a good time", never a refusal.
    assert no_good_time["ended_at"] == "NOT_AVAILABLE"
    assert no_good_time["turns"][-1]["node_id"] == "handler:not_available"
    routed = {**ANSWERS, "replacement.replaced_existing": False}
    body = check(await preview(REPLACEMENT, routed, identity_gate="PASSED"), "previewSurvey")
    assert {
        "section_alias": "replacement",
        "step_key": "downsides_explained",
        "reason": "ROUTED_PAST",
    } in body["skipped"]
    taken = next(t for t in body["turns"] if t["step_key"] == "replaced_existing")
    assert taken["route_taken"]
    assert "ROUTE" in taken["route_taken"]
    declined = {**ANSWERS, "purchase.purchase_confirmed": {"status": "DECLINED"}}
    assert (
        check(await preview(REPLACEMENT, declined, identity_gate="PASSED"), "previewSurvey")[
            "ended_at"
        ]
        == "END_UNVERIFIABLE"
    )
    partial = {k: v for k, v in ANSWERS.items() if not k.startswith("understanding")}
    body = check(await preview(REPLACEMENT, partial, identity_gate="PASSED"), "previewSurvey")
    assert (body["ended_at"], body["awaiting_step_key"]) == (
        "AWAITING_ANSWER",
        "understanding.features_explained",
    )
    # Nothing was stored and nothing was audited by any of the previews.
    assert await cp02.row_counts(database) == before
    assert await scalar(database, "SELECT count(*) FROM audit_events") == audit_rows
    # Refusals: a sample that does not fit the program, unknown or mistyped answers (no echo),
    # a persona without the permission, another market.
    bad = {**REPLACEMENT, "policy": {**REPLACEMENT["policy"], "product_type": "SENTINEL-9b1e"}}
    r = await preview(bad)
    assert r.status_code == 422
    assert "SENTINEL-9b1e" not in r.text
    assert r.json()["errors"][0]["pointer"].startswith("/sample_variables/policy/product_type")
    r = await preview(REPLACEMENT, {**ANSWERS, "no.such_question": True})
    assert (r.status_code, r.json()["errors"][0]["code"]) == (422, "unknown_question")
    r = await preview(REPLACEMENT, {**ANSWERS, "opening.good_time": "SENTINEL-9b1e"})
    assert r.status_code == 422
    assert "SENTINEL-9b1e" not in r.text
    assert (await preview(REPLACEMENT, who="platform-admin")).status_code == 403
    assert (await preview(REPLACEMENT, who=MKR_MY)).status_code == 404
    assert (
        await scalar(
            database,
            "SELECT count(*) FROM survey_versions "
            "WHERE definition_document::text LIKE '%SENTINEL-9b1e%'",
        )
        == 0
    )


async def test_service_follow_up_uses_the_same_engine(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """Generic platform (AC-F004-071 a, authoring and assignment with version-1 rules): a
    non-insurance survey is previewed, and a request is assigned to it, with no structure
    change and no program-specific code."""
    structure = await scalar(database, STRUCTURE_SQL)
    sfu = await m2.by_code(api, "survey", "SFU_STANDARD")
    program = await m2.program_version_id(api, SFU)
    variables = cp02.follow_up("SFU-PREVIEW-1")["variables"]
    variables = {**variables, "follow_up": {**variables["follow_up"], "topics": ["NEXT_STEPS"]}}
    answers = {
        "opening.good_time": True,
        "verification.display_name": "anything",
        "service.issue_resolved": False,
        "service.satisfaction_score": 4,
        "service.what_could_improve": "Faster replies.",
        "service.contact_again": "YES_PHONE",
        "next_steps.next_steps_clear": True,
        "conclusion.anything_else": "No.",
    }
    r = await api.post(
        f"{SV}/{sfu['active_version']['version_id']}/preview",
        headers=staff("ops"),
        json={
            "program_version_id": program,
            "language": "en",
            "sample_variables": variables,
            "sample_answers": answers,
            "identity_gate": "PASSED",
        },
    )
    body = check(r, "previewSurvey")
    assert body["ended_at"] == "CONCLUSION"
    texts = " ".join(t["text"] for t in body["turns"])
    assert "Callback Assistant from the organisation." in texts  # the survey's own greeting
    # Nothing about the customer's request is said before verification (refinement F-6; owner
    # correction at the close of Milestone 2): the opening is neutral.
    opening = " ".join(t["text"] for t in body["turns"] if t["frame_stage"] == "OPENING").lower()
    assert "service request" not in opening
    assert "purchase" not in opening
    assert variables["service_request"]["ticket_reference"] not in opening
    assert body["completion"] == "COMPLETED"
    assert body["conversation_disposition"] == "COMPLETED"
    assert body["mandatory_not_asked"] == []
    assert variables["service_request"]["ticket_reference"] in texts
    assert "A colleague may follow up" in texts  # a concern was noted: the other closing
    assert [t["step_key"] for t in body["turns"] if t["section_alias"] == "service"] == [
        "issue_resolved",
        "satisfaction_score",
        "what_could_improve",
        "contact_again",
    ]
    # A request that names the survey is now assigned to the live, executable version.
    request = {**cp02.follow_up("SFU-M2-READY"), "survey_code": "SFU_STANDARD"}
    r = await api.post(INTAKE, headers=cp02.source_a(), json=request)
    assert r.status_code == 201, r.text
    case = (
        await api.get(f"/api/v1/callback-cases/{r.json()['case_id']}", headers=staff("ops"))
    ).json()
    assert case["status"] == "READY"
    assert case["assignment"]["survey_version_id"] == sfu["active_version"]["version_id"]
    # Without a named survey the program still has no default: the case waits, as in CP-02.
    r = await api.post(INTAKE, headers=cp02.source_a(), json=cp02.follow_up("SFU-M2-PENDING"))
    case = (
        await api.get(f"/api/v1/callback-cases/{r.json()['case_id']}", headers=staff("ops"))
    ).json()
    assert (case["status"], case["assignment_reason"]) == (
        "PENDING_ASSIGNMENT",
        "NO_DEFAULT_SURVEY",
    )
    assert await scalar(database, STRUCTURE_SQL) == structure


async def test_routing_picture_is_generated_and_links_findings(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-025, -057: compiled for a draft with errors; read-only; stable."""
    draft = await new_survey(
        api,
        "GRAPH",
        inline(
            "body",
            question("first", routes=[{"when": {"always": True}, "go_to": {"step": "nowhere"}}]),
            question("second", required=False, on_decline="CONTINUE"),
        ),
    )
    url = f"{SV}/{draft['version_id']}/graph"
    graph = check(await api.get(url, headers=staff(MKR_A)), "getSurveyGraph")
    assert graph["stored"] is False
    assert graph["start_node_id"] == "frame:opening"
    assert check(await api.get(url, headers=staff(MKR_A)), "getSurveyGraph") == graph
    report = await m2.validate(api, "survey", draft["version_id"])
    assert {"SUR-009", "SUR-011", "SUR-013"} <= m2.codes(report)
    step_nodes = {n["step_key"]: n for n in graph["nodes"] if n["kind"] == "STEP"}
    assert step_nodes["first"]["section_alias"] == "body"
    assert step_nodes["first"]["required"] is True
    assert step_nodes["full_name"]["module_code"] == "GEN_IDENTITY"
    # A client cannot supply or change the graph.
    body = m2.save_body("survey", draft, {**draft["definition_document"]})
    for method in ("put", "post", "patch", "delete"):
        assert (await getattr(api, method)(url, headers=staff(MKR_A))).status_code in (405, 415)
    body["graph"] = {"nodes": []}
    assert (
        await api.put(f"{SV}/{draft['version_id']}", headers=staff(MKR_A), json=body)
    ).status_code == 422
    forged = {
        **draft["definition_document"],
        "graph": {"compiler_version": "x", "nodes": [], "edges": []},
    }
    saved = await m2.save(api, "survey", draft, forged)
    again = check(await api.get(url, headers=staff(MKR_A)), "getSurveyGraph")
    assert len(again["nodes"]) == len(graph["nodes"])
    assert saved["document_form"] == "AUTHORING"


# --- publish checks and survey selection ----------------------------------------------------


async def test_publish_is_checked_against_the_programs_that_can_select_the_survey(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-042, AC-F005-012 (c) and the reconciled ASN-005 / ASN-015 (version-1 rules)."""
    # A survey written for the insurance program; nothing selects it yet.
    incompatible = await new_survey(
        api,
        "NEEDS_POLICY",
        inline(
            "body",
            question("q", applicable_if={"fact": "input:/policy/is_replacement", "op": "is_true"}),
        ),
    )
    live = await m2.release(api, "survey", incompatible)
    assert live["state"] == "ACTIVE"  # nothing selects it yet: no program to check against

    # A rule set of the service program that lists it is an error, not a silent acceptance.
    program_draft = await cp03.draft_from_live(api, SFU)
    rule = (await api.get(f"{PV}/{program_draft['version_id']}", headers=staff(MKR_A))).json()[
        "bundled_rule_set"
    ]
    rule_version = (await api.get(f"{RS}/{rule['version_id']}", headers=staff(MKR_A))).json()
    body = {
        "expected_row_version": rule_version["row_version"],
        "rule_document": {
            "allowed_survey_codes": ["SFU_STANDARD", "NEEDS_POLICY", "NOT_AUTHORED"],
            "default_survey_code": "SFU_STANDARD",
        },
        "test_scenarios": [],
    }
    assert (
        await api.put(f"{RS}/{rule['version_id']}", headers=staff(MKR_A), json=body)
    ).status_code == 200
    report = (await api.post(f"{RS}/{rule['version_id']}/validate", headers=staff(MKR_A))).json()
    findings = {(f["code"], f["severity"], f["pointer"]): f["params"] for f in report["findings"]}
    assert findings[("ASN-005", "E", "/allowed_survey_codes/1")]["survey_code"] == "NEEDS_POLICY"
    gap = findings[("ASN-005", "E", "/allowed_survey_codes/1")]
    assert gap["fact"].startswith("input:/")
    assert gap["reason"] == "missing"
    # Deliberately listed but not authored yet: a warning to accept; its cases would wait.
    assert findings[("ASN-015", "W", "/allowed_survey_codes/2")]["survey_code"] == "NOT_AUTHORED"
    assert ("ASN-015", "W", "/allowed_survey_codes/0") not in findings  # live and compatible
    r = await api.post(
        f"{PV}/{program_draft['version_id']}/submit",
        headers=staff(MKR_A),
        json={
            "expected_row_version": program_draft["row_version"],
            "change_note": "x",
            "acknowledged_warnings": await cp03.acks(api, PV, program_draft["version_id"]),
        },
    )
    assert (r.status_code, r.json()["code"]) == (409, "VALIDATION_BLOCKED")

    # With the incompatible survey removed and a default set, the release goes live; then a new
    # version of the default survey that no longer fits is blocked at publish, with the reason.
    body["rule_document"] = {
        "allowed_survey_codes": ["SFU_STANDARD"],
        "default_survey_code": "SFU_STANDARD",
    }
    body["expected_row_version"] += 1
    assert (
        await api.put(f"{RS}/{rule['version_id']}", headers=staff(MKR_A), json=body)
    ).status_code == 200
    fresh = (await api.get(f"{PV}/{program_draft['version_id']}", headers=staff(MKR_A))).json()
    released = await m2_release_program(api, fresh)
    assert released["state"] == "ACTIVE"
    r = await api.post(INTAKE, headers=cp02.source_a(), json=cp02.follow_up("SFU-M2-DEFAULT"))
    case = (
        await api.get(f"/api/v1/callback-cases/{r.json()['case_id']}", headers=staff("ops"))
    ).json()
    assert (case["status"], case["assignment"]["basis"]) == ("READY", "DEFAULT_SURVEY")

    sfu_draft = await m2.new_draft(api, "survey", "SFU_STANDARD")
    changed = m2.clone(sfu_draft["definition_document"])
    changed["sections"][3]["inline"]["steps"].append(
        question(
            "score_known",
            required=False,
            on_decline="CONTINUE",
            applicable_if={"fact": "input:/follow_up/previous_score", "op": "gte", "value": 5},
        )
    )
    saved = await m2.save(
        api, "survey", sfu_draft, changed, reference_program_version_id=released["version_id"]
    )
    pending = await cp03.submit(api, saved, base=SV)
    approved = (await cp03.approve(api, pending, base=SV)).json()
    r = await cp03.publish(api, approved, base=SV)
    blocked = check(r, "publishSurveyVersion")
    assert (r.status_code, blocked["code"]) == (409, "PUBLISH_BLOCKED")
    assert blocked["detail"] == "SERVICE_FOLLOW_UP:v2:input:/follow_up/previous_score:optional"
    assert (await m2.get_version(api, "survey", approved["version_id"]))["state"] == "APPROVED"
    # A live survey that live survey selection can choose cannot be retired.
    sfu = await m2.by_code(api, "survey", "SFU_STANDARD")
    current = await m2.get_version(api, "survey", sfu["active_version"]["version_id"], CHK)
    r = await api.post(
        f"{SV}/{current['version_id']}/retire",
        headers=staff(CHK),
        json={"expected_row_version": current["row_version"], "reason_code": "NO_LONGER_USED"},
    )
    assert (r.status_code, r.json()["code"]) == (409, "IN_USE")
    assert r.json()["detail"] == "SELECTED_BY_LIVE_SURVEY_SELECTION"


async def m2_release_program(api: httpx.AsyncClient, draft: dict[str, Any]) -> dict[str, Any]:
    pending = await cp03.submit(api, draft)
    approved = await cp03.approve(api, pending)
    assert approved.status_code == 200, approved.text
    live = await cp03.publish(api, approved.json())
    assert live.status_code == 200, live.text
    body: dict[str, Any] = live.json()
    return body


async def test_publishing_never_changes_an_existing_case(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-043 (module, conversation style and survey)."""
    request = {**cp02.follow_up("SFU-M2-PINNED"), "survey_code": "SFU_STANDARD"}
    r = await api.post(INTAKE, headers=cp02.source_a(), json=request)
    case_id = r.json()["case_id"]
    digest_sql = (
        "SELECT md5(string_agg(t, '|' ORDER BY t)) FROM (SELECT c::text FROM callback_cases c "
        "UNION ALL SELECT s::text FROM case_context_snapshots s UNION ALL "
        "SELECT a::text FROM case_assignments a) AS x(t)"
    )
    digest = await scalar(database, digest_sql)
    v1 = (await m2.by_code(api, "survey", "SFU_STANDARD"))["active_version"]["version_id"]
    for kind, code in (
        ("module", "SERVICE_SATISFACTION"),
        ("profile", "FOLLOW_UP_FRIENDLY"),
        ("survey", "SFU_STANDARD"),
    ):
        draft = await m2.new_draft(api, kind, code)
        doc = m2.clone(draft["definition_document"])
        if kind == "survey":
            doc["metadata"]["description"] = "Changed"
            draft = await m2.save(
                api,
                kind,
                draft,
                doc,
                reference_program_version_id=await m2.program_version_id(api, SFU),
            )
        else:
            doc["description"] = "Changed"
            draft = await m2.save(api, kind, draft, doc)
        assert (await m2.release(api, kind, draft))["state"] == "ACTIVE"
        assert await scalar(database, digest_sql) == digest, kind
    case = (await api.get(f"/api/v1/callback-cases/{case_id}", headers=staff("ops"))).json()
    assert case["assignment"]["survey_version_id"] == v1
    assert (await m2.get_version(api, "survey", v1))["state"] == "SUPERSEDED"
    r = await api.post(
        INTAKE,
        headers=cp02.source_a(),
        json={**cp02.follow_up("SFU-M2-NEW"), "survey_code": "SFU_STANDARD"},
    )
    new_case = (
        await api.get(f"/api/v1/callback-cases/{r.json()['case_id']}", headers=staff("ops"))
    ).json()
    assert new_case["assignment"]["survey_version_id"] != v1

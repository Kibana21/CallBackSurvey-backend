"""Covers AC-F005-001, -002, -003, -006..-009, -011, -013, -014, -016..-025, -031, -033..-037,
-039, -040, -042 (API level) and the owner's Milestone 3 scenarios: higher- and lower-priority
match, several matching rules with one selected survey, default, missing information, UNKNOWN
results, no eligible survey, explicit pending, manual assignment, reassignment before and refusal
after an attempt, held and withdrawn versions, new rules not changing existing assignments,
identical replay, no customer value in decision records, several applicable modules, mandatory
questions across module boundaries and module versions not affecting frozen surveys.

Intake is exercised through the real intake operation; nothing here calls the engine directly.
Every CP-03 response is validated against the contract schema for its operation and status."""

from __future__ import annotations

import copy
import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from callbacksurvey.modules.assignment import faults
from callbacksurvey.modules.organisation.service import get_by_code
from callbacksurvey.modules.surveys.synthetic_seed import load_manifest, seed_cp03
from tests.support import cp02, cp03, m2, m3
from tests.support.cp02 import staff
from tests.support.cp03 import check
from tests.support.m3 import CASES, CHK, MKR, OPS, PSV, SFU, SUP

pytestmark = pytest.mark.db
SV = m2.SV


async def _count(db: Database, sql: str, **params: Any) -> int:
    async with db.session() as s:
        return int(await s.scalar(text(sql), params) or 0)


async def _accept(
    api: httpx.AsyncClient, program: str, scenario: str, ref: str, **change: Any
) -> dict[str, Any]:
    variables = m3.customer(program, scenario)
    for path, value in change.items():
        node = variables
        *parents, leaf = path.split("__")
        for p in parents:
            node = node[p]
        node[leaf] = value
    r = await m3.intake(api, program, variables, ref)
    assert r.status_code == 201, r.text
    body: dict[str, Any] = r.json()
    return body


async def test_fixture_selection_set_is_published_through_the_lifecycle(
    api: httpx.AsyncClient, database: Database
) -> None:
    world = await m3.world(api, database)
    counts = world["fixture_counts"]
    assert counts["program_versions_published"] == 3  # the seeded one, then one per program
    assert counts["rule_sets"] == 2
    assert counts["drafts_set_aside"] == 0
    assert counts["modules"] == 11
    assert counts["surveys"] == 6
    for program, rules in ((PSV, 4), (SFU, 2)):
        pv, live = await m3.live_rule_set(api, program)
        assert live["rule_schema_version"] == 2
        assert live["state"] == "ACTIVE"
        assert len(live["rule_document"]["rules"]) == rules
        assert live["test_scenarios"] == list(m3.scenarios(program).values())
        report = await m3.validate_rules(api, live["version_id"])
        assert report["error_count"] == 0, report
        assert [s["passed"] for s in report["scenario_results"]] == [True] * len(
            live["test_scenarios"]
        )
        # Release evidence lists every scenario with its expected and actual result (AC-014).
        reviews = await api.get(
            cp03.REVIEWS, headers=staff(CHK), params={"decision": "APPROVED", "limit": 100}
        )
        review = next(i for i in reviews.json()["items"] if i["version_id"] == live["version_id"])
        r = await api.get(f"{cp03.REVIEWS}/{review['review_id']}", headers=staff(CHK))
        evidence = check(r, "getConfigurationReview")["evidence"]
        assert len(evidence["scenario_results"]) == len(live["test_scenarios"])
        assert all(s["expected"] == s["actual"] for s in evidence["scenario_results"])
        assert evidence["test_only"] is True
        assert pv
    # A second run changes nothing (idempotent).
    settings = api.app.state.settings  # type: ignore[attr-defined]
    async with database.session() as s:
        org = await get_by_code(s, settings.organisation_code)
    assert org is not None
    again = await seed_cp03(database, settings, org, load_manifest(), selection=True)
    assert not any(again.values())


@pytest.mark.parametrize(
    ("scenario", "survey", "basis", "winner"),
    [
        ("remote-ilp", "PSV_ILP_NFTF", "RULE_MATCH", "ilp-nftf"),  # higher-priority rule
        ("high-risk", "PSV_DETAILED", "RULE_MATCH", "high-risk"),
        ("elevated-risk", "PSV_ENHANCED", "RULE_MATCH", "elevated-risk"),  # lower priority
        ("large-rider", "PSV_ENHANCED", "RULE_MATCH", "large-rider"),
        ("ordinary-sale", "PSV_GENERAL", "DEFAULT_SURVEY", None),  # default
        ("remote-ilp-high-risk", "PSV_ILP_NFTF", "RULE_MATCH", "ilp-nftf"),  # two rules apply
        ("rider-without-cover", "PSV_GENERAL", "DEFAULT_SURVEY", None),  # unknown, skipped
    ],
)
async def test_intake_selects_the_survey_and_records_one_decision(
    api: httpx.AsyncClient,
    database: Database,
    scenario: str,
    survey: str,
    basis: str,
    winner: str | None,
) -> None:
    await m3.world(api, database)
    receipt = await _accept(api, PSV, scenario, f"M3-{scenario}")
    assert receipt["status"] == "READY"
    case = await m3.case(api, receipt["case_id"])
    a = case["assignment"]
    assert (a["survey_code"], a["basis"]) == (survey, basis)
    pv, live = await m3.live_rule_set(api, PSV)
    assert a["program_version_id"] == pv
    assert a["assignment_rule_version_id"] == live["version_id"]
    page = await m3.decisions(api, receipt["case_id"])
    assert page["pinned_survey_version_status"] == "AVAILABLE"
    assert page["has_attempt"] is False
    (d,) = page["items"]
    assert (d["trigger"], d["sequence"], d["actor_ref"]) == ("INTAKE", 1, "system:intake")
    assert d["assignment_id"] == a["assignment_id"]
    assert d["rule_set_version_no"] == live["version_no"]
    assert d["outcome"]["kind"] == "ASSIGNED"
    assert d["outcome"]["survey_version_id"] == a["survey_version_id"]
    assert d["outcome"]["survey_title"]
    assert [r["priority"] for r in d["rules"]] == [10, 20, 30, 40]  # evaluated in this order
    assert [r["rule_id"] for r in d["rules"] if r["winner"]] == ([winner] if winner else [])
    decided = next((i for i, r in enumerate(d["rules"]) if r["winner"]), len(d["rules"]))
    assert all(r["result"] == "NOT_EVALUATED" for r in d["rules"][decided + 1 :])
    if scenario == "rider-without-cover":
        skipped = d["rules"][3]
        assert skipped["result"] == "UNKNOWN_SKIPPED"
        assert skipped["missing_fields"] == ["input:/policy/riders"]
    # Exactly one decision, written with the case; the configuration hash is reproducible.
    assert (
        await _count(
            database,
            "SELECT count(*) FROM assignment_decisions d JOIN callback_cases c ON c.id = d.case_id "
            "WHERE c.id = :c AND d.xmin = c.xmin",
            c=receipt["case_id"],
        )
        == 1
    )


async def test_calculated_fields_drive_rules_and_stay_in_the_protected_detail(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-009, -017, -037: the platform computes the field; its value is protected."""
    await m3.world(api, database)
    variables = m3.customer(PSV, "high-risk")
    variables["customer"]["name"] = "SENTINEL-4c7d Person"
    variables["policy"]["premium"]["amount"] = "61234.56"
    r = await m3.intake(api, PSV, variables, "M3-derived")
    assert r.status_code == 201, r.text
    case_id = r.json()["case_id"]
    page = await m3.decisions(api, case_id, OPS)  # case.read is enough for the summary
    d = page["items"][0]
    assert "derived_facts" not in d
    assert all("conditions" not in rule for rule in d["rules"])
    assert "HIGH" not in json.dumps(d)
    detail_url = f"{CASES}/{case_id}/assignment-decisions/{d['decision_id']}"
    r = await api.get(detail_url, headers=staff(OPS))  # no case.read_context
    assert r.status_code == 403
    before = await _count(
        database, "SELECT count(*) FROM audit_events WHERE action = 'case.assignment_detail_viewed'"
    )
    r = await api.get(detail_url, headers=staff(SUP))
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    detail = check(r, "getCaseAssignmentDecisionDetail")
    assert [(f["name"], f["value"], f["matched_row"]) for f in detail["derived_facts"]] == [
        ("risk_tier", "HIGH", 0)
    ]
    assert detail["derived_facts"][0]["classification"] == "CONFIDENTIAL"
    high = next(rule for rule in detail["rules"] if rule["rule_id"] == "high-risk")
    assert high["conditions"] == [
        {"pointer": "", "fact": "derived:risk_tier", "op": "eq", "value": "HIGH", "result": "TRUE"}
    ]
    assert (
        await _count(
            database,
            "SELECT count(*) FROM audit_events WHERE action = 'case.assignment_detail_viewed'",
        )
        == before + 1
    )
    # Which sections are expected to apply, from intake information only.
    expected = {s["alias"]: s["applicability"] for s in detail["expected_sections"]}
    assert expected == {
        "opening": "ALWAYS",
        "verification": "ALWAYS",
        "purchase": "ALWAYS",
        "understanding": "ALWAYS",
        "investment_linked": "DOES_NOT_APPLY",
        "replacement": "DOES_NOT_APPLY",
        "enhanced": "APPLIES",
        "conclusion": "ALWAYS",
    }
    # No submitted value anywhere outside the encrypted snapshot (AC-F005-017).
    async with database.session() as s:
        for table, column in (
            ("assignment_decisions", "summary::text || detail::text"),
            ("case_events", "payload::text"),
            ("outbox_events", "envelope::text"),
            ("audit_events", "details::text"),
        ):
            rows = await s.execute(text(f"SELECT {column} FROM {table}"))  # noqa: S608
            blob = " ".join(str(row[0]) for row in rows)
            assert "SENTINEL-4c7d" not in blob, table
            assert "61234.56" not in blob, table
            assert "actual_value" not in blob, table
    # Append-only: a decision can be neither changed nor removed (AC-F005-016).
    async with database.session() as s:
        for sql in (
            "UPDATE assignment_decisions SET outcome = 'PENDING' WHERE case_id = :c",
            "DELETE FROM assignment_decisions WHERE case_id = :c",
        ):
            with pytest.raises(Exception, match="CONFIG_APPEND_ONLY"):
                await s.execute(text(sql), {"c": case_id})
            await s.rollback()


async def test_missing_information_unknown_and_explicit_pending(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-007, -008, -009 (UNRESOLVED): the platform does not guess; the case waits."""
    await m3.world(api, database)
    missing = await _accept(api, SFU, "missing-previous-score", "M3-missing")
    assert missing["status"] == "PENDING_ASSIGNMENT"
    case = await m3.case(api, missing["case_id"])
    assert case["assignment"] is None
    assert case["assignment_reason"] == "RULE_INPUT_UNKNOWN"
    d = (await m3.decisions(api, missing["case_id"]))["items"][0]
    assert d["outcome"]["kind"] == "PENDING"
    assert d["assignment_id"] is None
    assert d["rules"][0]["result"] == "UNKNOWN_BLOCKED"
    assert d["rules"][0]["missing_fields"] == ["derived:follow_up_priority"]  # a name, no value
    assert d["rules"][1]["result"] == "NOT_EVALUATED"
    r = await api.get(
        f"{CASES}/{missing['case_id']}/assignment-decisions/{d['decision_id']}", headers=staff(SUP)
    )
    detail = check(r, "getCaseAssignmentDecisionDetail")
    assert detail["derived_facts"][0]["value"] == "UNRESOLVED"
    assert detail["derived_facts"][0]["matched_row"] is None
    # Nothing matches and the rule set says to wait: an explicit pending outcome.
    waiting = await _accept(api, SFU, "no-match", "M3-nomatch")
    case = await m3.case(api, waiting["case_id"])
    assert (case["status"], case["assignment_reason"]) == ("PENDING_ASSIGNMENT", "NO_RULE_MATCHED")
    events = await api.get(f"{CASES}/{waiting['case_id']}/timeline", headers=staff(SUP))
    assert [e["event_type"] for e in events.json()["items"]] == [
        "CALLBACK_REQUEST_ACCEPTED",
        "CASE_ASSIGNMENT_REQUIRED",
    ]
    assert await _count(database, "SELECT count(*) FROM case_assignments") == 0
    # The non-insurance program has its own fields, rules, modules and survey.
    priority = await _accept(api, SFU, "priority", "M3-priority")
    assert (await m3.case(api, priority["case_id"]))["assignment"]["survey_code"] == "SFU_PRIORITY"
    both = await _accept(api, SFU, "both-apply", "M3-both")
    d = (await m3.decisions(api, both["case_id"]))["items"][0]
    assert d["outcome"]["survey_code"] == "SFU_PRIORITY"  # several rules apply, one survey


async def test_explicit_requests_are_off_unless_approved_and_never_substituted(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-003, -031: a named survey is honoured only when permitted; never replaced."""
    await m3.world(api, database)
    before = await cp02.row_counts(database)
    r = await m3.intake(api, PSV, m3.customer(PSV, "ordinary-sale"), "M3-req-1", "PSV_ILP_NFTF")
    assert r.status_code == 422, r.text
    assert r.json()["errors"] == [{"pointer": "/survey_code", "code": "survey_not_permitted"}]
    assert await cp02.row_counts(database) == before
    # The maker turns explicit requests on: a warning the checker sees, and a required scenario.
    _pv, draft = await m3.new_rule_draft(api, PSV)
    assert draft["rule_document"]["explicit_request"] == "DISABLED"
    document = {**draft["rule_document"], "explicit_request": "ALLOW_LISTED"}
    saved = await m3.save_rules(api, draft, document, draft["test_scenarios"])
    report = await m3.validate_rules(api, saved["version_id"])
    assert ("ASN-013", "W") in {(f["code"], f["severity"]) for f in report["findings"]}
    missing = [f for f in report["findings"] if f["code"] == "ASN-014"]
    assert [f["params"]["missing"] for f in missing] == ["request_rejected"]
    rejected = {
        "scenario_id": "request-outside-list",
        "name": "A sending system names a survey that is not permitted",
        "variables": m3.customer(PSV, "ordinary-sale"),
        "requested_survey_code": "PSV_STANDARD",
        "expected": {
            "outcome": "REQUEST_REJECTED",
            "survey_code": None,
            "pending_reason": None,
            "rule_id": None,
        },
    }
    saved = await m3.save_rules(api, saved, document, [*draft["test_scenarios"], rejected])
    await m3.release_rules(api, saved)
    ok = await m3.intake(api, PSV, m3.customer(PSV, "ordinary-sale"), "M3-req-2", "PSV_ILP_NFTF")
    assert ok.status_code == 201, ok.text
    case = await m3.case(api, ok.json()["case_id"])
    assert (case["assignment"]["survey_code"], case["assignment"]["basis"]) == (
        "PSV_ILP_NFTF",
        "REQUESTED_SURVEY",
    )
    d = (await m3.decisions(api, ok.json()["case_id"]))["items"][0]
    assert d["outcome"]["step"] == "EXPLICIT_REQUEST"
    assert not any(rule["result"] == "MATCHED" for rule in d["rules"])
    for code in ("PSV_STANDARD", "NO_SUCH_SURVEY"):
        r = await m3.intake(api, PSV, m3.customer(PSV, "ordinary-sale"), f"M3-{code}", code)
        assert r.status_code == 422


async def test_rule_set_validation_blocks_what_must_be_blocked(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-001, -011, -013, -014, -038: defects are findings; gaps in scenarios block."""
    await m3.world(api, database)
    _pv, draft = await m3.new_rule_draft(api, PSV)
    base, scenarios = draft["rule_document"], draft["test_scenarios"]

    async def codes(document: dict[str, Any], tests: list[dict[str, Any]]) -> set[tuple[str, str]]:
        nonlocal draft
        draft = await m3.save_rules(api, draft, document, tests)
        report = await m3.validate_rules(api, draft["version_id"])
        return {(f["code"], f["severity"]) for f in report["findings"]}

    def changed(index: int, **fields: Any) -> dict[str, Any]:
        document: dict[str, Any] = copy.deepcopy(base)
        document["rules"][index].update(fields)
        return document

    assert ("ASN-002", "E") in await codes(changed(1, priority=10), scenarios)
    assert ("ASN-002", "E") in await codes(changed(1, rule_id="ilp-nftf"), scenarios)
    bad_fact = {"fact": "answer:purchase.purchase_confirmed", "op": "is_true"}
    assert ("ASN-003", "E") in await codes(changed(0, when=bad_fact), scenarios)
    not_defined = {"fact": "derived:not_defined", "op": "eq", "value": "X"}
    assert ("ASN-003", "E") in await codes(changed(0, when=not_defined), scenarios)
    wrong_op = {"fact": "input:/policy/product_type", "op": "gt", "value": "ILP"}
    assert ("ASN-003", "E") in await codes(changed(0, when=wrong_op), scenarios)
    assert ("ASN-004", "E") in await codes(
        changed(0, then={"survey_code": "SFU_STANDARD"}), scenarios
    )
    same = copy.deepcopy(base["rules"][0]["when"])
    assert ("ASN-006", "E") in await codes(changed(1, when=same), scenarios)
    assert ("ASN-006", "E") in await codes(changed(0, when={"always": True}), scenarios)
    # Sound rules: overlaps are information, "skip when missing" is a warning, nothing blocks.
    found = await codes(base, scenarios)
    assert ("ASN-007", "I") in found
    assert ("ASN-008", "W") in found
    assert not any(severity == "E" for _code, severity in found)
    # A scenario whose expectation is wrong, or whose customer record does not fit: blocked.
    wrong = copy.deepcopy(scenarios)
    wrong[0]["expected"]["survey_code"] = "PSV_GENERAL"
    assert ("ASN-010", "E") in await codes(base, wrong)
    invalid = copy.deepcopy(scenarios)
    del invalid[0]["variables"]["policy"]["product_type"]
    assert ("ASN-010", "E") in await codes(base, invalid)
    # Required coverage: remove the scenario of a rule, then the one that takes the default.
    for gone, what in (("remote-ilp", "rule"), ("high-risk", "rule")):
        kept = [s for s in scenarios if s["scenario_id"] not in (gone, "remote-ilp-high-risk")]
        report_codes = await codes(base, kept)
        assert ("ASN-014", "E") in report_codes, what
    no_default = [
        s for s in scenarios if s["scenario_id"] not in ("ordinary-sale", "rider-without-cover")
    ]
    assert ("ASN-014", "E") in await codes(base, no_default)
    r = await api.post(
        f"{cp03.RS}/{draft['version_id']}/submit",
        headers=staff(MKR),
        json={
            "expected_row_version": draft["row_version"],
            "change_note": "Synthetic change for a test",
            "acknowledged_warnings": [],
        },
    )
    assert r.status_code == 409
    assert r.json()["code"] == "VALIDATION_BLOCKED"


async def test_simulator_explains_with_the_same_engine_and_stores_nothing(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-019, -020: every rule evaluated, synthetic values shown, nothing persisted."""
    await m3.world(api, database)
    pv, live = await m3.live_rule_set(api, PSV)
    before = await cp02.row_counts(database)
    audits = await _count(database, "SELECT count(*) FROM audit_events")
    r = await m3.simulate(api, pv, live["version_id"], m3.customer(PSV, "remote-ilp-high-risk"))
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    result = check(r, "simulateAssignment")
    assert result["trigger"] == "SIMULATION"
    assert result["would_remain_pending"] is False
    assert result["outcome"]["survey_code"] == "PSV_ILP_NFTF"
    live_survey = await m2.by_code(api, "survey", "PSV_ILP_NFTF")
    assert result["outcome"]["survey_version_no"] == live_survey["active_version"]["version_no"]
    assert [f["value"] for f in result["derived_facts"]] == ["HIGH"]
    rules = {rule["rule_id"]: rule for rule in result["rules"]}
    assert not any(rule["result"] == "NOT_EVALUATED" for rule in result["rules"])
    assert rules["ilp-nftf"]["winner"] is True
    assert rules["ilp-nftf"]["also_matches"] is False
    assert rules["high-risk"]["result"] == "MATCHED"
    assert rules["high-risk"]["also_matches"] is True
    assert rules["high-risk"]["winner"] is False
    assert rules["elevated-risk"]["result"] == "NOT_MATCHED"
    first = rules["ilp-nftf"]["conditions"][0]
    assert (first["fact"], first["result"], first["actual_value"]) == (
        "input:/policy/product_type",
        "TRUE",
        "ILP",
    )
    # Which sections of the selected survey would apply, and which depend on the conversation.
    sections = {s["alias"]: s["applicability"] for s in result["expected_sections"]}
    assert sections["nftf_channel"] == "APPLIES"
    assert sections["replacement"] == "DOES_NOT_APPLY"
    # It is what intake does.
    receipt = await _accept(api, PSV, "remote-ilp-high-risk", "M3-sim-equal")
    stored = (await m3.decisions(api, receipt["case_id"]))["items"][0]
    assert stored["outcome"]["survey_code"] == result["outcome"]["survey_code"]
    after = await cp02.row_counts(database)
    assert after["callback_cases"] == before["callback_cases"] + 1  # only the real intake
    # A profile with missing information: why the case would wait.
    spv, slive = await m3.live_rule_set(api, SFU)
    r = await m3.simulate(api, spv, slive["version_id"], m3.customer(SFU, "missing-previous-score"))
    waiting = check(r, "simulateAssignment")
    assert waiting["would_remain_pending"] is True
    assert waiting["outcome"]["pending_reason"] == "RULE_INPUT_UNKNOWN"
    assert waiting["missing_fields"] == ["derived:follow_up_priority"]
    assert waiting["rules"][1]["result"] == "MATCHED"  # still explained, not used
    # A draft can be simulated; invalid customer records and other people's scopes cannot.
    _pv, draft = await m3.new_rule_draft(api, PSV)
    r = await m3.simulate(api, pv, draft["version_id"], m3.customer(PSV, "ordinary-sale"), MKR)
    assert check(r, "simulateAssignment")["rule_set_state"] == "DRAFT"
    broken = m3.customer(PSV, "ordinary-sale")
    broken["policy"]["product_type"] = "SENTINEL-4c7d"
    r = await m3.simulate(api, pv, live["version_id"], broken)
    assert r.status_code == 422
    assert "SENTINEL-4c7d" not in r.text
    r = await m3.simulate(api, spv, live["version_id"], m3.customer(SFU, "priority"))
    assert r.status_code == 422  # the rule set belongs to another program version
    r = await m3.simulate(
        api, pv, live["version_id"], m3.customer(PSV, "ordinary-sale"), requested="PSV_GENERAL"
    )
    assert check(r, "simulateAssignment")["outcome"]["kind"] == "REQUEST_REJECTED"
    for who in (SUP, "auditor", "platform-admin"):
        r = await m3.simulate(api, pv, live["version_id"], m3.customer(PSV, "ordinary-sale"), who)
        assert r.status_code == 403, who
    # Nothing was stored or audited by any simulation.
    final = await cp02.row_counts(database)
    assert final["callback_cases"] == before["callback_cases"] + 1
    assert await _count(database, "SELECT count(*) FROM assignment_decisions") == 1
    assert (
        await _count(
            database,
            "SELECT count(*) FROM audit_events WHERE action NOT LIKE 'intake.%' "
            "AND action NOT LIKE 'config.%' AND action <> 'access.denied'",
        )
        <= audits
    )


async def test_supervisor_assigns_reassigns_and_is_refused_after_an_attempt(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-021, -022, -023: C3 and C4 with reasons; history kept; refusals change nothing."""
    await m3.world(api, database)
    waiting = await _accept(api, SFU, "no-match", "M3-sup-1")
    case_id = waiting["case_id"]
    page = await m3.decisions(api, case_id)
    assert {s["survey_code"]: s["selectable"] for s in page["selectable_surveys"]} == {
        "SFU_STANDARD": True,
        "SFU_PRIORITY": True,
    }
    # Re-checking the rules still selects nothing: a successful command, the case keeps waiting.
    r = await m3.assign(api, case_id, "REEVALUATE", "RULES_PUBLISHED")
    assert r.status_code == 200, r.text
    result = check(r, "assignCase")
    assert result["decision"]["outcome"]["kind"] == "PENDING"
    assert result["decision"]["trigger"] == "REEVALUATION"
    assert result["case"]["status"] == "PENDING_ASSIGNMENT"
    assert result["pinned_survey_version_status"] is None
    assert await _count(database, "SELECT count(*) FROM case_assignments") == 0
    assert (
        await _count(
            database,
            "SELECT count(*) FROM audit_events WHERE action = 'case.assignment_reevaluated'",
        )
        == 1
    )
    # Refusals: outside the permitted list, stale version, callers without the permission.
    r = await m3.assign(api, case_id, "SELECT_SURVEY", survey_code="PSV_GENERAL")
    assert r.status_code == 422
    assert r.json()["errors"][0]["code"] == "survey_not_permitted"
    r = await m3.assign(api, case_id, "SELECT_SURVEY", survey_code="SFU_STANDARD", row_version=99)
    assert r.status_code == 409
    assert r.json()["code"] == "VERSION_CONFLICT"
    for who in (OPS, MKR, CHK, "auditor"):
        r = await m3.assign(api, case_id, "REEVALUATE", who=who, row_version=0)
        assert r.status_code == 403, who
    # The supervisor chooses a survey: READY, basis MANUAL_SELECTION, reason recorded.
    r = await m3.assign(api, case_id, "SELECT_SURVEY", "OPERATIONAL_DECISION", "SFU_STANDARD")
    assert r.status_code == 200, r.text
    result = check(r, "assignCase")
    first = result["case"]["assignment"]
    assert result["case"]["status"] == "READY"
    assert result["case"]["assignment_reason"] is None
    assert (first["survey_code"], first["basis"]) == ("SFU_STANDARD", "MANUAL_SELECTION")
    assert result["decision"]["trigger"] == "MANUAL_SELECTION"
    assert result["decision"]["reason_code"] == "OPERATIONAL_DECISION"
    assert result["decision"]["actor_type"] == "STAFF"
    # Reassignment before any attempt: the old row is kept unaltered and superseded.
    async with database.session() as s:
        digest = await s.scalar(
            text("SELECT md5(a::text) FROM case_assignments a WHERE id = :i"),
            {"i": first["assignment_id"]},
        )
    r = await m3.assign(api, case_id, "SELECT_SURVEY", "INCORRECT_ASSIGNMENT", "SFU_PRIORITY")
    assert r.status_code == 200, r.text
    second = check(r, "assignCase")["case"]["assignment"]
    assert second["survey_code"] == "SFU_PRIORITY"
    async with database.session() as s:
        rows = (
            await s.execute(
                text(
                    "SELECT id::text, supersedes_id::text, reason_code, md5(a::text) "
                    "FROM case_assignments a WHERE case_id = :c ORDER BY effective_at"
                ),
                {"c": case_id},
            )
        ).all()
    assert [(row[0], row[1], row[2]) for row in rows] == [
        (first["assignment_id"], None, "OPERATIONAL_DECISION"),
        (second["assignment_id"], first["assignment_id"], "INCORRECT_ASSIGNMENT"),
    ]
    assert rows[0][3] == digest  # the replaced assignment is byte-identical
    history = await m3.decisions(api, case_id)
    assert [d["sequence"] for d in history["items"]] == [4, 3, 2, 1]  # newest first, all kept
    assert [d["trigger"] for d in history["items"]] == [
        "MANUAL_SELECTION",
        "MANUAL_SELECTION",
        "REEVALUATION",
        "INTAKE",
    ]
    timeline = await api.get(f"{CASES}/{case_id}/timeline", headers=staff(SUP))
    assert [e["event_type"] for e in timeline.json()["items"]] == [
        "CALLBACK_REQUEST_ACCEPTED",
        "CASE_ASSIGNMENT_REQUIRED",
        "CASE_ASSIGNED",
        "CASE_ASSIGNED",
    ]
    assert (
        await _count(database, "SELECT count(*) FROM audit_events WHERE action = 'case.assigned'")
        == 1
    )
    assert (
        await _count(database, "SELECT count(*) FROM audit_events WHERE action = 'case.reassigned'")
        == 1
    )
    # Once a call attempt exists, assignment can no longer be changed (RS-4).
    await cp02.add_ended_attempt(database, uuid.UUID(case_id), "ENDED", "NO_ANSWER")
    snapshot = await cp02.row_counts(database)
    r = await m3.assign(api, case_id, "SELECT_SURVEY", "INCORRECT_ASSIGNMENT", "SFU_STANDARD")
    assert r.status_code == 409
    assert r.json()["code"] == "INVALID_STATE_TRANSITION"
    assert await cp02.row_counts(database) == snapshot
    assert (await m3.decisions(api, case_id))["has_attempt"] is True
    # A cancelled case cannot be assigned either.
    other = await _accept(api, SFU, "no-match", "M3-sup-2")
    c = await m3.case(api, other["case_id"])
    r = await api.post(
        f"{CASES}/{other['case_id']}/cancel",
        headers=staff(SUP),
        json={"reason_code": "OPERATIONAL_ERROR", "expected_row_version": c["row_version"]},
    )
    assert r.status_code == 200, r.text
    r = await m3.assign(api, other["case_id"], "REEVALUATE")
    assert r.status_code == 409
    assert r.json()["code"] == "INVALID_STATE_TRANSITION"


async def test_new_rules_change_no_existing_case_and_pending_cases_wait_to_be_rechecked(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-024, -025, -042: publishing assigns nothing; re-checking is explicit and bounded;
    an identical replay returns the stored decision."""
    await m3.world(api, database)
    ready = await _accept(api, SFU, "satisfaction-topic", "M3-keep-1")
    pending = [await _accept(api, SFU, "no-match", f"M3-wait-{i}") for i in range(3)]
    other = await _accept(api, PSV, "ordinary-sale", "M3-other")
    async with database.session() as s:
        digests = {
            str(row[0]): row[1]
            for row in await s.execute(
                text("SELECT id, md5(a::text) FROM case_assignments a ORDER BY id")
            )
        }
    decisions_before = await _count(database, "SELECT count(*) FROM assignment_decisions")
    # New rules: everything that has no priority now gets the standard follow-up.
    _pv, draft = await m3.new_rule_draft(api, SFU)
    document = {
        **draft["rule_document"],
        "default": {"action": "ASSIGN", "survey_code": "SFU_STANDARD"},
    }
    tests = copy.deepcopy(draft["test_scenarios"])
    for sc in tests:
        if sc["scenario_id"] == "no-match":
            sc["expected"] = {
                "outcome": "ASSIGNED",
                "survey_code": "SFU_STANDARD",
                "pending_reason": None,
                "rule_id": None,
            }
    saved = await m3.save_rules(api, draft, document, tests)
    published = await m3.release_rules(api, saved)
    assert published["state"] == "ACTIVE"
    # Publishing changed no case: same assignments, no new decisions, still waiting.
    async with database.session() as s:
        now = {
            str(row[0]): row[1]
            for row in await s.execute(
                text("SELECT id, md5(a::text) FROM case_assignments a ORDER BY id")
            )
        }
    assert now == digests
    assert await _count(database, "SELECT count(*) FROM assignment_decisions") == decisions_before
    for p in pending:
        assert (await m3.case(api, p["case_id"]))["status"] == "PENDING_ASSIGNMENT"
    # An identical replay returns the original receipt; nothing is re-evaluated under new rules.
    r = await m3.intake(api, SFU, m3.customer(SFU, "no-match"), "M3-wait-0")
    assert r.status_code == 200
    assert r.json()["case_id"] == pending[0]["case_id"]
    assert r.json()["status"] == "PENDING_ASSIGNMENT"
    assert await _count(database, "SELECT count(*) FROM assignment_decisions") == decisions_before
    # A new request uses the new rules.
    fresh = await _accept(api, SFU, "no-match", "M3-fresh")
    assert fresh["status"] == "READY"
    # The supervisor re-checks the waiting cases of this program only, two at a time.
    program = await cp03.program_by_code(api, SFU)
    url = f"{cp03.PROGRAMS}/{program['program_id']}/pending-case-reevaluations"
    for who in (OPS, MKR, CHK):
        r = await api.post(url, headers=staff(who), json={"reason_code": "RULES_PUBLISHED"})
        assert r.status_code == 403, who
    r = await api.post(url, headers=staff(SUP), json={"reason_code": "RULES_PUBLISHED", "limit": 2})
    assert r.status_code == 200, r.text
    batch = check(r, "reevaluatePendingCases")
    assert (batch["evaluated"], batch["assigned"], batch["more_remaining"]) == (2, 2, True)
    first_batch = {i["case_id"] for i in batch["items"]}
    assert first_batch < {p["case_id"] for p in pending}  # only this program's waiting cases
    r = await api.post(url, headers=staff(SUP), json={"reason_code": "RULES_PUBLISHED"})
    batch = check(r, "reevaluatePendingCases")
    assert (batch["evaluated"], batch["assigned"], batch["more_remaining"]) == (1, 1, False)
    for p in pending:
        c = await m3.case(api, p["case_id"])
        assert c["status"] == "READY"
        assert c["assignment"]["basis"] == "DEFAULT_SURVEY"
        d = (await m3.decisions(api, p["case_id"]))["items"][0]
        assert (d["trigger"], d["reason_code"]) == ("REEVALUATION", "RULES_PUBLISHED")
    assert (
        await _count(database, "SELECT count(*) FROM audit_events WHERE action = 'case.assigned'")
        == 3
    )
    # Cases that were READY keep exactly what they had.
    for receipt in (ready, other):
        c = await m3.case(api, receipt["case_id"])
        assert digests[c["assignment"]["assignment_id"]]
        assert len((await m3.decisions(api, receipt["case_id"]))["items"]) == 1
    r = await api.post(
        url, headers=staff(SUP), json={"reason_code": "RULES_PUBLISHED", "limit": 101}
    )
    assert r.status_code == 422


async def test_hold_release_and_withdraw_keep_content_and_stop_new_assignments(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-033..-036, -042: only the checker; content never changes; affected cases are
    listed; nothing is reassigned automatically; the previous version is not revived."""
    await m3.world(api, database)
    survey = await m2.by_code(api, "survey", "PSV_ILP_NFTF")
    version_id = survey["active_version"]["version_id"]
    held_case = await _accept(api, PSV, "remote-ilp", "M3-hold-1")
    attempted = await _accept(api, PSV, "remote-ilp", "M3-hold-2")
    await cp02.add_ended_attempt(database, uuid.UUID(attempted["case_id"]), "ENDED", "NO_ANSWER")
    elsewhere = await _accept(api, PSV, "ordinary-sale", "M3-hold-3")

    async def digest() -> Any:
        async with database.session() as s:
            return (
                await s.execute(
                    text(
                        "SELECT state, content_hash, definition_hash, "
                        "md5(definition_document::text) "
                        "FROM survey_versions WHERE id = :i"
                    ),
                    {"i": version_id},
                )
            ).one()

    before = await digest()
    hold = {"reason_code": "DEFECT_FOUND", "comment": "Synthetic hold for a test"}
    for who in (SUP, MKR, OPS, "platform-admin"):
        r = await api.post(f"{SV}/{version_id}/hold", headers=staff(who), json=hold)
        assert r.status_code == 403, who
    r = await api.post(f"{SV}/{version_id}/hold", headers=staff(CHK), json=hold)
    assert r.status_code == 200, r.text
    detail = check(r, "placeSurveyVersionHold")
    assert detail["state"] == "ACTIVE"
    assert detail["availability"] == "ON_HOLD"
    assert detail["hold"]["reason_code"] == "DEFECT_FOUND"
    assert await digest() == before
    r = await api.post(f"{SV}/{version_id}/hold", headers=staff(CHK), json=hold)
    assert r.status_code == 409
    assert r.json()["code"] == "HOLD_EXISTS"
    # Affected open cases, split by whether a call attempt exists. No case was changed.
    r = await api.get(f"{SV}/{version_id}/affected-cases", headers=staff(SUP))
    affected = check(r, "listSurveyVersionAffectedCases")["items"]
    assert {(a["case_id"], a["has_attempt"]) for a in affected} == {
        (held_case["case_id"], False),
        (attempted["case_id"], True),
    }
    r = await api.get(
        f"{SV}/{version_id}/affected-cases", headers=staff(SUP), params={"has_attempt": "false"}
    )
    assert [a["case_id"] for a in r.json()["items"]] == [held_case["case_id"]]
    page = await m3.decisions(api, held_case["case_id"])
    assert page["pinned_survey_version_status"] == "ON_HOLD"  # the start-of-call check refuses
    assert (await m3.decisions(api, elsewhere["case_id"]))["pinned_survey_version_status"] == (
        "AVAILABLE"
    )
    assert (await m3.case(api, held_case["case_id"]))["status"] == "READY"
    # While held, the version is not assigned: a new matching request waits.
    blocked = await _accept(api, PSV, "remote-ilp", "M3-hold-4")
    c = await m3.case(api, blocked["case_id"])
    assert (c["status"], c["assignment_reason"]) == ("PENDING_ASSIGNMENT", "SURVEY_VERSION_ON_HOLD")
    page = await m3.decisions(api, blocked["case_id"])
    assert {s["survey_code"]: s["selectable"] for s in page["selectable_surveys"]}[
        "PSV_ILP_NFTF"
    ] is False
    r = await m3.assign(api, blocked["case_id"], "SELECT_SURVEY", survey_code="PSV_ILP_NFTF")
    assert r.status_code == 422
    # Release: assignable again; the waiting case is not assigned until someone re-checks it.
    r = await api.post(
        f"{SV}/{version_id}/hold/release", headers=staff(CHK), json={"comment": "Checked"}
    )
    assert check(r, "releaseSurveyVersionHold")["availability"] == "AVAILABLE"
    r = await api.post(
        f"{SV}/{version_id}/hold/release", headers=staff(CHK), json={"comment": "Checked"}
    )
    assert r.status_code == 409
    assert r.json()["code"] == "NO_ACTIVE_HOLD"
    assert (await m3.case(api, blocked["case_id"]))["status"] == "PENDING_ASSIGNMENT"
    r = await m3.assign(api, blocked["case_id"], "REEVALUATE", "SURVEY_PUBLISHED")
    assert check(r, "assignCase")["case"]["assignment"]["survey_code"] == "PSV_ILP_NFTF"
    assert await digest() == before
    # Withdraw: allowed although the rules select the survey; not reversible; content unchanged.
    live = await m2.get_version(api, "survey", version_id, CHK)
    body = {
        "expected_row_version": live["row_version"],
        "reason_code": "INCORRECT_CONTENT",
        "comment": "Synthetic withdrawal for a test",
    }
    r = await api.post(f"{SV}/{version_id}/withdraw", headers=staff(SUP), json=body)
    assert r.status_code == 403
    r = await api.post(f"{SV}/{version_id}/withdraw", headers=staff(CHK), json=body)
    assert r.status_code == 200, r.text
    gone = check(r, "withdrawSurveyVersion")
    assert gone["state"] == "WITHDRAWN"
    assert gone["availability"] == "WITHDRAWN"
    after = await digest()
    assert after[0] == "WITHDRAWN"
    assert after[1:] == before[1:]
    assert (
        await _count(
            database,
            "SELECT count(*) FROM survey_versions v JOIN surveys s ON s.id = v.survey_id "
            "WHERE s.survey_code = 'PSV_ILP_NFTF' AND v.state = 'ACTIVE'",
        )
        == 0
    )
    history = await api.get(f"{SV}/{version_id}/lifecycle-events", headers=staff(CHK))
    commands = [e["command"] for e in check(history, "listSurveyVersionLifecycleEvents")["items"]]
    assert {"HOLD_PLACED", "HOLD_RELEASED", "WITHDRAW"} <= set(commands)
    for action in ("hold_placed", "hold_released", "withdrawn"):
        assert (
            await _count(
                database,
                "SELECT count(*) FROM audit_events WHERE action = :a",
                a=f"config.version.{action}",
            )
            == 1
        ), action
    # New matching requests wait; pinned cases are flagged and only unattempted ones can move.
    waiting = await _accept(api, PSV, "remote-ilp", "M3-hold-5")
    c = await m3.case(api, waiting["case_id"])
    assert c["assignment_reason"] == "NO_ACTIVE_SURVEY_VERSION"
    assert (await m3.decisions(api, held_case["case_id"]))["pinned_survey_version_status"] == (
        "WITHDRAWN"
    )
    r = await m3.assign(
        api, held_case["case_id"], "SELECT_SURVEY", "SURVEY_VERSION_WITHDRAWN", "PSV_DETAILED"
    )
    assert r.status_code == 200, r.text
    moved = check(r, "assignCase")
    assert moved["case"]["assignment"]["survey_code"] == "PSV_DETAILED"
    assert moved["pinned_survey_version_status"] == "AVAILABLE"
    r = await m3.assign(
        api, attempted["case_id"], "SELECT_SURVEY", "SURVEY_VERSION_WITHDRAWN", "PSV_DETAILED"
    )
    assert r.status_code == 409  # an attempt exists: cancel and resubmit is the route
    c = await m3.case(api, attempted["case_id"])
    r = await api.post(
        f"{CASES}/{attempted['case_id']}/cancel",
        headers=staff(SUP),
        json={"reason_code": "OPERATIONAL_ERROR", "expected_row_version": c["row_version"]},
    )
    assert r.status_code == 200, r.text
    # Placement of a hold cannot be rewritten or removed behind the service.
    async with database.session() as s:
        for sql in (
            "UPDATE configuration_version_holds SET comment = 'x'",
            "DELETE FROM configuration_version_holds",
        ):
            with pytest.raises(Exception, match="CONFIG_"):
                await s.execute(text(sql))
            await s.rollback()


async def test_an_evaluator_failure_never_loses_a_request(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-039: the case is created waiting, with the reason; a later re-check resolves it."""
    await m3.world(api, database)
    settings = api.app.state.settings  # type: ignore[attr-defined]

    def explode(_point: str) -> None:
        raise RuntimeError("synthetic evaluator defect SENTINEL-4c7d")

    faults.install(settings, explode)
    try:
        receipt = await _accept(api, PSV, "remote-ilp", "M3-fault")
    finally:
        faults.install(settings, None)
    assert receipt["status"] == "PENDING_ASSIGNMENT"
    c = await m3.case(api, receipt["case_id"])
    assert c["assignment_reason"] == "EVALUATION_ERROR"
    d = (await m3.decisions(api, receipt["case_id"]))["items"][0]
    assert (d["outcome"]["pending_reason"], d["outcome"]["step"]) == ("EVALUATION_ERROR", "FAILURE")
    assert "SENTINEL" not in json.dumps(d)
    r = await m3.assign(api, receipt["case_id"], "REEVALUATE", "OPERATIONAL_DECISION")
    assert check(r, "assignCase")["case"]["assignment"]["survey_code"] == "PSV_ILP_NFTF"


async def test_one_survey_with_several_applicable_modules(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Owner demonstration §5.1: five synthetic customers through the detailed survey. Each gets
    one opening, one verification stage and one closing, whatever modules apply."""
    await m3.world(api, database)
    survey = await m2.by_code(api, "survey", "PSV_DETAILED")
    version_id = survey["active_version"]["version_id"]
    program = (await cp03.program_by_code(api, PSV))["active_version"]["version_id"]
    answers: dict[str, Any] = {
        "opening.good_time": True,
        "verification.full_name": "synthetic test customer",
        "purchase.purchase_confirmed": True,
        "purchase.payment_recall": "MONTHLY",
        "purchase.bought_for": "SELF",
        "understanding.features_explained": True,
        "understanding.risk_understanding": "UNDERSTOOD",
        "investment_linked.value_can_fall": True,
        "investment_linked.charges_explained": "CLEARLY",
        "replacement.replaced_existing": True,
        "replacement.downsides_explained": "IN_WRITING",
        "replacement.documents_received": ["COMPARISON"],
        "enhanced.decided_freely": True,
        "conclusion.anything_else": "Nothing else, thank you.",
    }
    customers: dict[str, tuple[dict[str, Any], set[str]]] = {
        "general only": ({}, set()),
        "investment-linked": ({"product": "ILP"}, {"investment_linked"}),
        "replacement": ({"repl": True}, {"replacement"}),
        "both": ({"product": "ILP", "repl": True}, {"investment_linked", "replacement"}),
        "all three": (
            {"product": "ILP", "repl": True, "selected": True, "amount": "60000.00"},
            {"investment_linked", "replacement", "enhanced"},
        ),
    }
    conditional = {"investment_linked", "replacement", "enhanced"}
    for name, (change, applies) in customers.items():
        variables = m3.customer(PSV, "ordinary-sale")
        variables["policy"]["product_type"] = change.get("product", "PAR")
        variables["policy"]["is_replacement"] = change.get("repl", False)
        variables["selected_client"] = change.get("selected", False)
        variables["policy"]["premium"]["amount"] = change.get("amount", "800.00")
        r = await api.post(
            f"{SV}/{version_id}/preview",
            headers=staff(OPS),
            json={
                "program_version_id": program,
                "language": "en",
                "sample_variables": variables,
                "sample_answers": answers,
            },
        )
        assert r.status_code == 200, (name, r.text)
        body = check(r, "previewSurvey")
        assert body["completion"] == "COMPLETED", name
        asked = {t["section_alias"] for t in body["turns"] if t["section_alias"]}
        assert asked & conditional == applies, name
        skipped = {s["section_alias"] for s in body["skipped"] if s["step_key"] is None}
        assert skipped == conditional - applies, name
        # One coherent conversation: the opening, the verification question and the closing
        # are each said once, however many modules apply.
        nodes = [t["node_id"] for t in body["turns"]]
        assert nodes.count("frame:closing") == 1, name
        assert nodes[-1] == "frame:closing", name
        assert nodes[0] == "frame:opening", name
        assert sum(1 for t in body["turns"] if t["frame_stage"] == "IDENTITY") == 1, name
        assert sum(1 for n in nodes if n == "gate:disclosure") == 2, name  # consent, availability
        # Every applicable mandatory question was asked.
        assert body["mandatory_not_asked"] == [], name
        mandatory = {"investment_linked": "value_can_fall", "enhanced": "decided_freely"}
        for alias, key in mandatory.items():
            asked_keys = [t["step_key"] for t in body["turns"] if t["section_alias"] == alias]
            assert (key in asked_keys) == (alias in applies), (name, alias)
    # Early endings are never shown as a completed survey, and nothing more is asked.
    base = {
        "program_version_id": program,
        "language": "en",
        "sample_variables": m3.customer(PSV, "ordinary-sale"),
        "sample_answers": answers,
    }
    endings = {
        "CONSENT_REFUSED": ("END_REFUSED", "REFUSED"),
        "NOT_AVAILABLE": ("NOT_AVAILABLE", "INCOMPLETE"),
        "WRONG_NUMBER": ("WRONG_PERSON", "WRONG_PERSON"),
        "CALLBACK_REQUEST": ("CALLBACK_REQUESTED", "CALLBACK_REQUESTED"),
        "REFUSAL": ("END_REFUSED", "REFUSED"),
        "OPT_OUT": ("OPTED_OUT", "REFUSED"),
        "HUMAN_HANDOFF": ("HANDOFF", "INCOMPLETE"),
    }
    for event, (ended_at, disposition) in endings.items():
        r = await api.post(
            f"{SV}/{version_id}/preview", headers=staff(OPS), json={**base, "customer_event": event}
        )
        body = check(r, "previewSurvey")
        assert (body["ended_at"], body["completion"]) == (ended_at, "ENDED_EARLY"), event
        assert body["conversation_disposition"] == disposition, event
        assert not any(t["step_key"] for t in body["turns"]), event  # no question was asked
        assert body["turns"][-1]["frame_stage"] == "HANDLER", event
        assert "frame:closing" not in [t["node_id"] for t in body["turns"]], event
        assert "purchase.purchase_confirmed" in body["mandatory_not_asked"], event
        opening = " ".join(t["text"] for t in body["turns"]).lower()
        assert "purchase" not in opening, event  # nothing disclosed before verification
    # The same events part-way through, and a failed verification.
    r = await api.post(
        f"{SV}/{version_id}/preview",
        headers=staff(OPS),
        json={
            **base,
            "customer_event": "CALLBACK_REQUEST",
            "customer_event_at": "understanding.features_explained",
        },
    )
    body = check(r, "previewSurvey")
    assert body["ended_at"] == "CALLBACK_REQUESTED"
    assert body["turns"][-1]["text"] == "When would suit you better?"
    assert body["mandatory_not_asked"] == ["understanding.features_explained"]
    r = await api.post(
        f"{SV}/{version_id}/preview", headers=staff(OPS), json={**base, "identity_gate": "FAILED"}
    )
    body = check(r, "previewSurvey")
    assert (body["ended_at"], body["completion"]) == ("END_UNVERIFIABLE", "ENDED_EARLY")
    assert body["conversation_disposition"] == "IDENTITY_UNVERIFIED"
    assert not any(t["section_alias"] == "purchase" for t in body["turns"])
    r = await api.post(
        f"{SV}/{version_id}/preview",
        headers=staff(OPS),
        json={**base, "customer_event": "REFUSAL", "customer_event_at": "no.such_question"},
    )
    assert r.status_code == 422


async def test_a_new_module_version_changes_no_frozen_survey_or_assignment(
    api: httpx.AsyncClient, database: Database
) -> None:
    """A published survey carries the module versions it pinned; a later module version changes
    neither the survey nor a case already assigned to it (ADR-006)."""
    await m3.world(api, database)
    receipt = await _accept(api, PSV, "high-risk", "M3-frozen")
    survey = await m2.by_code(api, "survey", "PSV_DETAILED")
    version_id = survey["active_version"]["version_id"]
    frozen = await m2.get_version(api, "survey", version_id)
    assignment = (await m3.case(api, receipt["case_id"]))["assignment"]
    # Publish version 2 of the enhanced-verification module with different wording.
    module = await m2.by_code(api, "module", "ENHANCED_VERIFICATION")
    r = await api.post(
        f"{m2.MODULES}/{module['module_id']}/versions",
        headers=staff(MKR),
        json={"based_on_version_id": module["active_version"]["version_id"]},
    )
    assert r.status_code == 201, r.text
    draft = r.json()
    document = copy.deepcopy(draft["definition_document"])
    document["steps"][0]["prompt"]["en"] = "A changed synthetic wording for version two?"
    r = await api.put(
        f"{m2.MV}/{draft['version_id']}",
        headers=staff(MKR),
        json={
            "expected_row_version": draft["row_version"],
            "definition_document": document,
            "reference_program_version_id": draft["reference_program_version_id"],
        },
    )
    assert r.status_code == 200, r.text
    pending = await cp03.submit(api, r.json(), base=m2.MV)
    r = await cp03.approve(api, pending, base=m2.MV)
    assert r.status_code == 200, r.text
    r = await cp03.publish(api, r.json(), base=m2.MV)
    assert r.status_code == 200, r.text
    after = await m2.get_version(api, "survey", version_id)
    assert after["content_hash"] == frozen["content_hash"]
    assert after["definition_hash"] == frozen["definition_hash"]
    assert after["definition_document"] == frozen["definition_document"]
    assert "A changed synthetic wording" not in json.dumps(after["definition_document"])
    assert (await m3.case(api, receipt["case_id"]))["assignment"] == assignment
    # The preview of the published survey still speaks the pinned wording.
    program = (await cp03.program_by_code(api, PSV))["active_version"]["version_id"]
    r = await api.post(
        f"{SV}/{version_id}/preview",
        headers=staff(OPS),
        json={
            "program_version_id": program,
            "language": "en",
            "sample_variables": m3.customer(PSV, "high-risk"),
            "sample_answers": {
                "opening.good_time": True,
                "verification.full_name": "synthetic test customer",
                "purchase.purchase_confirmed": True,
                "purchase.payment_recall": "MONTHLY",
                "purchase.bought_for": "SELF",
                "understanding.features_explained": True,
                "understanding.risk_understanding": "UNDERSTOOD",
            },
        },
    )
    body = check(r, "previewSurvey")
    assert body["awaiting_step_key"] == "enhanced.decided_freely"
    assert body["turns"][-1]["text"] == "Did you feel free to take your time before deciding?"
    # A new case is still pinned to the same published survey version (nothing is assembled
    # from live modules at assignment).
    again = await _accept(api, PSV, "high-risk", "M3-frozen-2")
    assert (await m3.case(api, again["case_id"]))["assignment"]["survey_version_id"] == version_id


async def test_a_route_may_not_skip_a_mandatory_question_of_another_module(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Mandatory questions across module boundaries (SUR-012): a module that can jump to the
    closing may not be followed by a module with a mandatory question that would be skipped."""
    await m3.world(api, database)
    draft = await m2.create(api, "survey", "SFU_CROSS_CHECK", "Cross-module check (synthetic)")
    document = m2.example("survey.SFU_PRIORITY.draft.json")
    document["sections"].insert(
        4, {"alias": "enhanced", "module": {"module_code": "ILP_UNDERSTANDING", "version_no": 1}}
    )
    program = (await cp03.program_by_code(api, PSV))["active_version"]["version_id"]
    r = await api.put(
        f"{SV}/{draft['version_id']}",
        headers=staff(MKR),
        json={
            "expected_row_version": draft["row_version"],
            "title": "Cross-module check (synthetic)",
            "definition_document": document,
            "reference_program_version_id": program,
        },
    )
    assert r.status_code == 200, r.text
    r = await api.post(f"{SV}/{draft['version_id']}/validate", headers=staff(MKR))
    report = check(r, "validateSurveyVersion")
    assert "SUR-012" in {f["code"] for f in report["findings"] if f["severity"] == "E"}


async def test_a_waiting_case_is_rechecked_against_its_own_program_version(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-032 (RS-2, RS-7): after a new program version with its own rules is live, a
    waiting case is still evaluated with the rules and customer fields of the program version
    it arrived under; a new request uses the new version."""
    await m3.world(api, database)
    old_pv, old_rules = await m3.live_rule_set(api, SFU)
    waiting = await _accept(api, SFU, "no-match", "M3-pinned-1")
    # A new program version goes live, carrying its own copy of the rules...
    await cp03.released(api, SFU)
    new_pv, carried = await m3.live_rule_set(api, SFU)
    assert new_pv != old_pv
    assert carried["version_id"] != old_rules["version_id"]
    # ...and its rules are then changed so that nothing waits any more.
    _pv, draft = await m3.new_rule_draft(api, SFU)
    document = {
        **draft["rule_document"],
        "default": {"action": "ASSIGN", "survey_code": "SFU_STANDARD"},
    }
    tests = copy.deepcopy(draft["test_scenarios"])
    for sc in tests:
        if sc["scenario_id"] == "no-match":
            sc["expected"] = {
                "outcome": "ASSIGNED",
                "survey_code": "SFU_STANDARD",
                "pending_reason": None,
                "rule_id": None,
            }
    await m3.release_rules(api, await m3.save_rules(api, draft, document, tests))
    fresh = await _accept(api, SFU, "no-match", "M3-pinned-2")
    assert fresh["status"] == "READY"
    assert (await m3.case(api, fresh["case_id"]))["program_version_id"] == new_pv
    # The waiting case is re-checked with the rules of its own program version: still waiting.
    r = await m3.assign(api, waiting["case_id"], "REEVALUATE", "RULES_PUBLISHED")
    result = check(r, "assignCase")
    assert result["case"]["status"] == "PENDING_ASSIGNMENT"
    assert result["case"]["program_version_id"] == old_pv
    assert result["decision"]["program_version_id"] == old_pv
    assert result["decision"]["rule_set_version_id"] == old_rules["version_id"]
    assert result["decision"]["outcome"]["pending_reason"] == "NO_RULE_MATCHED"
    # A supervisor may still choose from what that program version's rules permit.
    r = await m3.assign(api, waiting["case_id"], "SELECT_SURVEY", survey_code="SFU_STANDARD")
    chosen = check(r, "assignCase")
    assert chosen["case"]["assignment"]["program_version_id"] == old_pv
    assert chosen["case"]["assignment"]["assignment_rule_version_id"] == old_rules["version_id"]

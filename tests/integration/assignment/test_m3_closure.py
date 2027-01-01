"""Owner decisions at the close of Milestone 3 (instruction "CP-03 — Milestone 3 Closure and
Milestone 4 Final Integration", 1 Jan 2027), at API level.

Covers AC-F005-014 (independent expected results; an intentional mismatch is detected; changing
rules never rewrites a saved expectation; the approver sees expected and actual), AC-F005-033
and -035 (a hold does not redefine what the rules select, and never makes a held version
assignable), AC-F005-018 and -037 (protected explanations), the survey pick-list information
(owner decision 3.7), cases created before decisions were stored (3.10), and the single-survey,
several-modules composition checks of instruction section 4: actual intake, the survey the rules
select, and a preview of that exact survey version with the same synthetic customer.

Nothing here calls the selection engine directly: intake, the simulator, validation and the
preview are exercised through their real operations."""

from __future__ import annotations

import copy
import itertools
import json
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from callbacksurvey.modules.assignment import service as selection
from callbacksurvey.modules.conditions import engine as conditions
from callbacksurvey.modules.configuration import facts
from tests.support import cp03, m2, m3
from tests.support.cp02 import source_a, staff
from tests.support.cp03 import check
from tests.support.m3 import CASES, CHK, MKR, OPS, PSV, SFU, SUP

pytestmark = pytest.mark.db
SV = m2.SV


def _expect(survey: str | None, **more: Any) -> dict[str, Any]:
    """An author's own expectation: a survey, or waiting. No rule is named unless given."""
    if survey is None:
        return {"outcome": "PENDING", "survey_code": None, "pending_reason": None, **more}
    return {"outcome": "ASSIGNED", "survey_code": survey, "pending_reason": None, **more}


def _all_four() -> dict[str, Any]:
    """Investment-linked, sold remotely, a replacement, and a High calculated risk profile."""
    variables = m3.customer(PSV, "remote-ilp-high-risk")
    variables["policy"]["is_replacement"] = True
    assert variables["policy"]["product_type"] == "ILP"
    assert variables["policy"]["sales_channel"] == "NFTF"
    assert variables["selected_client"] is True
    return variables


async def _result(api: httpx.AsyncClient, version_id: str, scenario_id: str) -> dict[str, Any]:
    report = await m3.validate_rules(api, version_id)
    found: dict[str, Any] = next(
        r for r in report["scenario_results"] if r["scenario_id"] == scenario_id
    )
    return found


async def test_an_expected_result_is_the_authors_own_and_is_never_rewritten(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Owner decision 3.3. The author states what should happen; the engine only reports what
    does. A mismatch is a failing example that blocks Submit; changing the rules leaves every
    saved expectation exactly as it was written."""
    await m3.world(api, database)
    _pv, draft = await m3.new_rule_draft(api, PSV)
    document, scenarios = draft["rule_document"], copy.deepcopy(draft["test_scenarios"])

    # 1. An expectation that differs from what the rules give, entered on purpose.
    mine = {
        "scenario_id": "my-own-expectation",
        "name": "High risk should get the general survey (deliberately wrong)",
        "variables": m3.customer(PSV, "high-risk"),
        "requested_survey_code": None,
        "expected": _expect("PSV_GENERAL"),
    }
    draft = await m3.save_rules(api, draft, document, [*scenarios, mine])
    assert draft["test_scenarios"][-1]["expected"] == mine["expected"]  # stored as written
    result = await _result(api, draft["version_id"], "my-own-expectation")
    assert result["passed"] is False
    assert result["expected"] == mine["expected"]
    assert result["actual"]["survey_code"] == "PSV_DETAILED"
    assert result["actual"]["rule_id"] == "high-risk"
    assert result["logical"]["survey_code"] == "PSV_DETAILED"
    assert result["survey_status"] == "AVAILABLE"
    report = await m3.validate_rules(api, draft["version_id"])
    failing = [f for f in report["findings"] if f["code"] == "ASN-010"]
    assert [(f["severity"], f["params"]["scenario_id"]) for f in failing] == [
        ("E", "my-own-expectation")
    ]
    r = await api.post(
        f"{cp03.RS}/{draft['version_id']}/submit",
        headers=staff(MKR),
        json={
            "expected_row_version": draft["row_version"],
            "change_note": "Synthetic change for a test",
            "acknowledged_warnings": await cp03.acks(api, cp03.RS, draft["version_id"]),
        },
    )
    assert (r.status_code, r.json()["code"]) == (409, "VALIDATION_BLOCKED")

    # 2. The author corrects the expectation by hand, without naming a rule: it passes, and a
    #    named rule is checked only when the author names one.
    mine["expected"] = _expect("PSV_DETAILED")
    draft = await m3.save_rules(api, draft, document, [*scenarios, mine])
    assert (await _result(api, draft["version_id"], "my-own-expectation"))["passed"] is True
    named = {**mine, "expected": _expect("PSV_DETAILED", rule_id="elevated-risk")}
    draft = await m3.save_rules(api, draft, document, [*scenarios, named])
    assert (await _result(api, draft["version_id"], "my-own-expectation"))["passed"] is False
    waits = {**mine, "expected": _expect(None)}
    draft = await m3.save_rules(api, draft, document, [*scenarios, waits])
    assert (await _result(api, draft["version_id"], "my-own-expectation"))["passed"] is False
    draft = await m3.save_rules(api, draft, document, [*scenarios, mine])

    # 3. The rules change (the high-risk rule is switched off). No saved expectation is touched;
    #    the examples that relied on that rule now fail and say what the rules give instead.
    before = json.dumps(draft["test_scenarios"], sort_keys=True)
    changed = copy.deepcopy(document)
    next(r for r in changed["rules"] if r["rule_id"] == "high-risk")["enabled"] = False
    draft = await m3.save_rules(api, draft, changed, draft["test_scenarios"])
    r = await api.get(f"{cp03.RS}/{draft['version_id']}", headers=staff(MKR))
    stored = check(r, "getRuleSetVersion")
    assert json.dumps(stored["test_scenarios"], sort_keys=True) == before
    result = await _result(api, draft["version_id"], "my-own-expectation")
    assert result["expected"] == mine["expected"]
    assert result["passed"] is False
    assert result["actual"]["survey_code"] == "PSV_GENERAL"  # no rule applies any more
    fixture = await _result(api, draft["version_id"], "high-risk")
    assert fixture["passed"] is False
    assert fixture["expected"]["survey_code"] == "PSV_DETAILED"
    async with database.session() as s:
        saved = await s.scalar(
            text("SELECT test_scenarios::text FROM assignment_rule_versions WHERE id = :i"),
            {"i": draft["version_id"]},
        )
    assert json.dumps(json.loads(str(saved)), sort_keys=True) == before

    # 4. With the rule back on, the version is submitted: the approver's release evidence lists
    #    every example with what it should give and what it gave.
    draft = await m3.save_rules(api, draft, document, draft["test_scenarios"])
    pending = await cp03.submit(api, draft, base=cp03.RS)
    r = await api.get(f"{cp03.REVIEWS}/{pending['current_review_id']}", headers=staff(CHK))
    review = check(r, "getConfigurationReview")
    evidence = {s["scenario_id"]: s for s in review["evidence"]["scenario_results"]}
    assert set(evidence) == {s["scenario_id"] for s in draft["test_scenarios"]}
    assert all(s["passed"] for s in evidence.values())
    shown = evidence["my-own-expectation"]
    assert shown["expected"] == mine["expected"]
    assert (shown["actual"]["survey_code"], shown["actual"]["rule_id"]) == (
        "PSV_DETAILED",
        "high-risk",
    )


async def test_a_hold_does_not_change_what_the_rules_select_and_never_makes_it_assignable(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Owner decision 3.5. Three separate things: the survey the rules select, whether it can be
    used now, and what actually happens to a case."""
    await m3.world(api, database)
    pv, live = await m3.live_rule_set(api, PSV)
    survey = await m2.by_code(api, "survey", "PSV_ILP_NFTF")
    version_id = survey["active_version"]["version_id"]
    r = await api.post(
        f"{SV}/{version_id}/hold",
        headers=staff(CHK),
        json={"reason_code": "DEFECT_FOUND", "comment": "Synthetic hold for a test"},
    )
    assert r.status_code == 200, r.text

    # The test example still passes (the rules are right), and says the survey is on hold.
    result = await _result(api, live["version_id"], "remote-ilp")
    assert result["passed"] is True
    assert result["logical"]["survey_code"] == "PSV_ILP_NFTF"
    assert result["survey_status"] == "ON_HOLD"
    report = await m3.validate_rules(api, live["version_id"])
    assert not [f for f in report["findings"] if f["severity"] == "E"]
    options = {o["survey_code"]: o for o in report["survey_options"]}
    assert options["PSV_ILP_NFTF"]["status"] == "ON_HOLD"

    # The simulator shows the same three things for the same customer.
    r = await m3.simulate(api, pv, live["version_id"], m3.customer(PSV, "remote-ilp"))
    sim = check(r, "simulateAssignment")
    assert sim["outcome"]["kind"] == "PENDING"
    assert sim["outcome"]["survey_code"] == "PSV_ILP_NFTF"  # what the rules select
    assert sim["outcome"]["pending_reason"] == "SURVEY_VERSION_ON_HOLD"  # why it cannot be used
    assert sim["would_remain_pending"] is True  # what happens to a case
    assert next(r for r in sim["rules"] if r["winner"])["rule_id"] == "ilp-nftf"

    # Passing examples make nothing assignable: intake waits, and a supervisor cannot choose it.
    r = await m3.intake(api, PSV, m3.customer(PSV, "remote-ilp"), "M3C-hold-1")
    assert r.status_code == 201, r.text
    held = await m3.case(api, r.json()["case_id"])
    assert (held["status"], held["assignment_reason"]) == (
        "PENDING_ASSIGNMENT",
        "SURVEY_VERSION_ON_HOLD",
    )
    page = await m3.decisions(api, held["case_id"])
    assert {s["survey_code"]: s["selectable"] for s in page["selectable_surveys"]}[
        "PSV_ILP_NFTF"
    ] is False
    r = await m3.assign(api, held["case_id"], "SELECT_SURVEY", survey_code="PSV_ILP_NFTF")
    assert r.status_code == 422
    assert r.json()["errors"][0]["code"] == "survey_not_permitted"
    r = await m3.assign(api, held["case_id"], "REEVALUATE", "RULES_PUBLISHED")
    again = check(r, "assignCase")
    assert again["case"]["status"] == "PENDING_ASSIGNMENT"
    assert again["decision"]["outcome"]["pending_reason"] == "SURVEY_VERSION_ON_HOLD"
    async with database.session() as s:
        assert int(await s.scalar(text("SELECT count(*) FROM case_assignments")) or 0) == 0


async def test_pick_lists_offer_only_what_fits_and_the_service_still_checks(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Owner decision 3.7. The list sent for pick-lists marks what fits the program, what is not
    live yet and what does not fit; choosing something that does not fit is still refused by the
    service, and an existing unsuitable selection is reported rather than removed."""
    await m3.world(api, database)
    _pv, draft = await m3.new_rule_draft(api, PSV)
    report = await m3.validate_rules(api, draft["version_id"])
    options = {o["survey_code"]: o for o in report["survey_options"]}
    for code in ("PSV_GENERAL", "PSV_ILP_NFTF", "PSV_ENHANCED", "PSV_DETAILED"):
        assert options[code] == {
            "survey_code": code,
            "title": options[code]["title"],
            "status": "AVAILABLE",
            "fits": True,
            "configured": True,
        }
        assert options[code]["title"].startswith("Post-sale verification")
    # A survey written for the other program needs customer fields this program does not have.
    assert options["SFU_STANDARD"]["fits"] is False
    assert options["SFU_STANDARD"]["status"] == "INCOMPATIBLE"
    assert options["SFU_STANDARD"]["configured"] is False
    # The seeded placeholder has no questions: listed with its status, never as usable.
    assert options["PSV_STANDARD"]["status"] == "PLACEHOLDER"

    # Server-side: selecting the unsuitable survey anyway is an error that names it and stays
    # in the document (nothing is removed silently); a code nobody authored is a warning.
    document = copy.deepcopy(draft["rule_document"])
    document["allowed_survey_codes"] += ["SFU_STANDARD", "PSV_NOT_WRITTEN_YET"]
    draft = await m3.save_rules(api, draft, document, draft["test_scenarios"])
    assert "SFU_STANDARD" in draft["rule_document"]["allowed_survey_codes"]
    report = await m3.validate_rules(api, draft["version_id"])
    found = {(f["code"], f["severity"], f["params"].get("survey_code")) for f in report["findings"]}
    assert ("ASN-005", "E", "SFU_STANDARD") in found
    assert ("ASN-015", "W", "PSV_NOT_WRITTEN_YET") in found
    options = {o["survey_code"]: o for o in report["survey_options"]}
    assert options["SFU_STANDARD"]["configured"] is True
    assert options["PSV_NOT_WRITTEN_YET"] == {
        "survey_code": "PSV_NOT_WRITTEN_YET",
        "title": None,
        "status": "NOT_LIVE",
        "fits": True,
        "configured": True,
    }


async def test_protected_explanations_stay_protected(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Owner decision 3.9. Calculated values, condition results and expected sections of a real
    case are returned only with context access, each view audited. A user with case access
    alone, the sending system, and people without case access get none of it; events, outbox,
    audit and the summary carry no customer value and no calculated value."""
    await m3.world(api, database)
    variables = _all_four()
    variables["customer"]["name"] = "SENTINEL-4c7d Person"
    variables["policy"]["premium"]["amount"] = "61234.56"
    r = await m3.intake(api, PSV, variables, "M3C-protected")
    assert r.status_code == 201, r.text
    receipt = r.json()
    case_id = receipt["case_id"]
    # What the sending system gets back: status and references, no explanation.
    assert "HIGH" not in json.dumps(receipt)
    assert "expected_sections" not in json.dumps(receipt)
    page = await m3.decisions(api, case_id, OPS)
    summary = page["items"][0]
    blob = json.dumps(summary)
    # (The survey code and rule name are operational data and are shown; see the residual
    # inference note in configuration-authoring.md section 6.5.)
    for hidden in ("derived_facts", "conditions", "expected_sections", "HIGH", '"value"', "61234"):
        assert hidden not in blob, hidden
    url = f"{CASES}/{case_id}/assignment-decisions"
    detail_url = f"{url}/{summary['decision_id']}"
    # Restricted people and the machine client.
    for who in (OPS, MKR, CHK, "platform-admin"):
        r = await api.get(detail_url, headers=staff(who))
        assert r.status_code in (403, 404), who
        assert "expected_sections" not in r.text
    for who in (MKR, "platform-admin"):
        assert (await api.get(url, headers=staff(who))).status_code == 403, who
    for path in (url, detail_url):
        r = await api.get(path, headers=source_a())
        assert r.status_code == 403
        assert r.json()["code"] == "CREDENTIAL_TYPE_NOT_PERMITTED"
    # With context access: the detail, audited once per view, still without any customer value.
    r = await api.get(detail_url, headers=staff(SUP))
    detail = check(r, "getCaseAssignmentDecisionDetail")
    assert detail["derived_facts"][0]["value"] == "HIGH"
    assert {s["alias"] for s in detail["expected_sections"] if s["applicability"] == "APPLIES"} == {
        "investment_linked",
        "replacement",
        "nftf_channel",
        "enhanced",
    }
    assert "SENTINEL-4c7d" not in r.text
    assert "61234.56" not in r.text
    async with database.session() as s:
        viewed = await s.execute(
            text(
                "SELECT details::text FROM audit_events "
                "WHERE action = 'case.assignment_detail_viewed'"
            )
        )
        rows = [str(row[0]) for row in viewed]
        assert len(rows) == 1
        assert "HIGH" not in rows[0]  # the audit row says who looked at what, not the value
        for table, column in (
            ("case_events", "payload::text"),
            ("outbox_events", "envelope::text"),
            ("audit_events", "details::text"),
            ("assignment_decisions", "summary::text"),
        ):
            stored = await s.execute(text(f"SELECT {column} FROM {table}"))  # noqa: S608
            everything = " ".join(str(row[0]) for row in stored)
            for value in ("SENTINEL-4c7d", "61234.56", '"HIGH"', "expected_sections"):
                assert value not in everything, (table, value)


async def test_a_case_from_before_decisions_were_stored_has_no_invented_history(
    api: httpx.AsyncClient, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner decision 3.10. A case created before assignment decisions were persisted keeps its
    assignment and simply has no decision: nothing is fabricated or back-filled from the rules
    that are live now, and reading it writes nothing."""
    await m3.world(api, database)

    async def not_recorded(*_args: Any, **_kwargs: Any) -> None:
        return None  # the build before migration 0012 wrote no decision row

    with monkeypatch.context() as patch:
        patch.setattr(selection, "record", not_recorded)
        r = await m3.intake(api, PSV, m3.customer(PSV, "ordinary-sale"), "M3C-legacy")
    assert r.status_code == 201, r.text
    case_id = r.json()["case_id"]
    before = await m3.case(api, case_id)
    assert before["status"] == "READY"
    assert before["assignment"]["survey_code"] == "PSV_GENERAL"
    page = await m3.decisions(api, case_id)
    assert page["items"] == []
    async with database.session() as s:
        count = await s.scalar(
            text("SELECT count(*) FROM assignment_decisions WHERE case_id = :c"), {"c": case_id}
        )
    assert int(count or 0) == 0
    assert (await m3.case(api, case_id))["assignment"] == before["assignment"]


async def test_the_selected_survey_carries_every_module_the_customer_needs(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Instruction 4.1 and 4.2. A customer who is investment-linked, sold remotely, a
    replacement and High risk goes through real intake. Several rules apply; the first wins and
    one survey is assigned. That exact survey version is then previewed with the same customer:
    every applicable module is there, in one conversation."""
    await m3.world(api, database)
    variables = _all_four()
    r = await m3.intake(api, PSV, variables, "M3C-all-four")
    assert r.status_code == 201, r.text
    case = await m3.case(api, r.json()["case_id"])
    assert case["status"] == "READY"
    assignment = case["assignment"]
    assert (assignment["survey_code"], assignment["basis"]) == ("PSV_ILP_NFTF", "RULE_MATCH")
    async with database.session() as s:
        rows = await s.execute(
            text("SELECT count(*), count(DISTINCT survey_version_id) FROM case_assignments")
        )
        assert tuple(rows.one()) == (1, 1)  # exactly one survey for the case

    # Which rules applied: two, and the higher one decided (shown by the simulator, which
    # evaluates every rule for the same synthetic customer).
    pv, live = await m3.live_rule_set(api, PSV)
    sim = check(await m3.simulate(api, pv, live["version_id"], variables), "simulateAssignment")
    applied = [(r["rule_id"], r["winner"], r["also_matches"]) for r in sim["rules"]]
    assert applied[0] == ("ilp-nftf", True, False)
    assert ("high-risk", False, True) in applied
    assert sim["outcome"]["survey_version_id"] == assignment["survey_version_id"]

    # The exact assigned version, previewed with the same customer.
    answers: dict[str, Any] = {
        "opening.good_time": True,
        "verification.full_name": "synthetic test customer",
        "purchase.purchase_confirmed": True,
        "purchase.payment_recall": "MONTHLY",
        "purchase.bought_for": "SELF",
        "understanding.features_explained": True,
        "investment_linked.value_can_fall": True,
        "investment_linked.charges_explained": "CLEARLY",
        "replacement.replaced_existing": True,
        "replacement.downsides_explained": "IN_WRITING",
        "replacement.documents_received": ["COMPARISON"],
        "nftf_channel.adviser_contact": "VIDEO",
        "nftf_channel.documents_before": True,
        "enhanced.decided_freely": True,
        "conclusion.anything_else": "Nothing else, thank you.",
    }
    request = {
        "program_version_id": pv,
        "language": "en",
        "sample_variables": variables,
        "sample_answers": answers,
    }
    url = f"{SV}/{assignment['survey_version_id']}/preview"
    body = check(await api.post(url, headers=staff(OPS), json=request), "previewSurvey")
    assert body["completion"] == "COMPLETED"
    asked = [t["section_alias"] for t in body["turns"] if t["section_alias"]]
    order = list(dict.fromkeys(asked))
    assert order == [
        "opening",
        "verification",
        "purchase",
        "understanding",
        "investment_linked",
        "replacement",
        "nftf_channel",
        "enhanced",
        "conclusion",
    ]  # every applicable module, in the authored order
    assert body["mandatory_not_asked"] == []
    assert not [s for s in body["skipped"] if s["step_key"] is None]  # no module left out
    nodes = [t["node_id"] for t in body["turns"]]
    assert (nodes[0], nodes[-1]) == ("frame:opening", "frame:closing")
    assert nodes.count("frame:closing") == 1
    assert nodes.count("frame:disclosure") == 2  # one AI and one recording disclosure
    assert sum(1 for t in body["turns"] if t["frame_stage"] == "IDENTITY") == 1
    keys = [f"{t['section_alias']}.{t['step_key']}" for t in body["turns"] if t["step_key"]]
    assert len(keys) == len(set(keys))  # no question asked twice
    # Instruction 4.3: the general module no longer repeats the investment-linked question.
    assert "investment_linked.value_can_fall" in keys
    assert "understanding.risk_understanding" not in keys

    # Applicability known before the call is what the decision lists; the rest depends on the
    # conversation. A condition on an earlier answer changes what is asked.
    detail_page = await m3.decisions(api, case["case_id"])
    r = await api.get(
        f"{CASES}/{case['case_id']}/assignment-decisions/{detail_page['items'][0]['decision_id']}",
        headers=staff(SUP),
    )
    sections = {
        s["alias"]: s["applicability"]
        for s in check(r, "getCaseAssignmentDecisionDetail")["expected_sections"]
    }
    assert {a for a, v in sections.items() if v == "APPLIES"} == {
        "investment_linked",
        "replacement",
        "nftf_channel",
        "enhanced",
    }
    rushed = {**answers, "enhanced.decided_freely": False, "enhanced.pressure_note": "Too fast."}
    body = check(
        await api.post(url, headers=staff(OPS), json={**request, "sample_answers": rushed}),
        "previewSurvey",
    )
    assert "pressure_note" in [t["step_key"] for t in body["turns"]]
    not_replaced = {**answers, "replacement.replaced_existing": False}
    body = check(
        await api.post(url, headers=staff(OPS), json={**request, "sample_answers": not_replaced}),
        "previewSurvey",
    )
    assert body["completion"] == "COMPLETED"
    assert "downsides_explained" not in [t["step_key"] for t in body["turns"]]
    assert "decided_freely" in [t["step_key"] for t in body["turns"]]  # later modules still asked

    # One verification stage, with a legitimate retry inside it; nothing else is repeated.
    body = check(
        await api.post(url, headers=staff(OPS), json={**request, "identity_failed_attempts": 1}),
        "previewSurvey",
    )
    identity = [t for t in body["turns"] if t["frame_stage"] == "IDENTITY"]
    assert [t["step_key"] for t in identity] == ["full_name", "full_name"]
    assert identity[0]["route_taken"].endswith(":RETRY#1")
    assert body["completion"] == "COMPLETED"
    nodes = [t["node_id"] for t in body["turns"]]
    assert nodes.count("frame:opening") == 2  # greeting and purpose, once each, as before
    assert nodes.count("frame:closing") == 1
    # Verification that keeps failing ends the call; it is never shown as a completed survey.
    body = check(
        await api.post(url, headers=staff(OPS), json={**request, "identity_failed_attempts": 2}),
        "previewSurvey",
    )
    assert (body["ended_at"], body["completion"]) == ("END_UNVERIFIABLE", "ENDED_EARLY")
    assert not [t for t in body["turns"] if t["frame_stage"] == "BODY"]
    assert "purchase.purchase_confirmed" in body["mandatory_not_asked"]
    # A customer may still end early: not completed, and nobody presses on.
    body = check(
        await api.post(
            url,
            headers=staff(OPS),
            json={
                **request,
                "customer_event": "REFUSAL",
                "customer_event_at": "investment_linked.value_can_fall",
            },
        ),
        "previewSurvey",
    )
    assert body["completion"] == "ENDED_EARLY"
    assert "frame:closing" not in [t["node_id"] for t in body["turns"]]


async def test_no_rule_order_leaves_out_a_module_the_customer_needs(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Instruction 4.1, all supplied insurance variants. For every combination of product type,
    sales channel, replacement, selected client and premium, the one survey the rules select
    contains every library module whose own "when to include" condition holds for that customer.
    The expectation is derived from the module library, not written per survey."""
    await m3.world(api, database)
    pv, live = await m3.live_rule_set(api, PSV)
    r = await api.get(f"{cp03.PV}/{pv}", headers=staff(MKR))
    program = check(r, "getProgramVersion")
    registry = facts.program_registry(program["input_schema"], program["program_document"])
    case_facts = {
        "case:market_code": "SG",
        "case:program_code": PSV,
        "case:is_synthetic": True,
    }
    # Library modules that apply only to some customers, by what is known when a case arrives.
    conditional: dict[str, Any] = {}
    modules = check(
        await api.get(m2.MODULES, headers=staff(MKR), params={"limit": 100}), "listModules"
    )
    for item in modules["items"]:
        version = await m2.get_version(api, "module", item["active_version"]["version_id"])
        condition = version["definition_document"].get("applicable_if")
        if condition and not conditions.check(condition, registry, ""):
            conditional[item["module_code"]] = condition
    assert {"ILP_UNDERSTANDING", "REPLACEMENT_DECLARATION", "ENHANCED_VERIFICATION"} <= set(
        conditional
    )
    contents: dict[str, set[str]] = {}
    products = program["input_schema"]["properties"]["policy"]["properties"]["product_type"]["enum"]
    seen_surveys: set[str] = set()
    for product, channel, replaced, chosen, amount in itertools.product(
        products, ("F2F", "NFTF"), (False, True), (False, True), ("800.00", "60000.00")
    ):
        variables = m3.customer(PSV, "ordinary-sale")
        variables["policy"]["product_type"] = product
        variables["policy"]["sales_channel"] = channel
        variables["policy"]["is_replacement"] = replaced
        variables["selected_client"] = chosen
        variables["policy"]["premium"]["amount"] = amount
        who = (product, channel, replaced, chosen, amount)
        sim = check(await m3.simulate(api, pv, live["version_id"], variables), "simulateAssignment")
        assert sim["outcome"]["kind"] == "ASSIGNED", who
        version_id = sim["outcome"]["survey_version_id"]
        if version_id not in contents:
            survey = await m2.get_version(api, "survey", version_id)
            contents[version_id] = {
                s["module"]["module_code"]
                for s in survey["definition_document"]["sections"]
                if "module" in s
            }
        seen_surveys.add(sim["outcome"]["survey_code"])
        inputs = facts.lookup_in(variables, case_facts)
        lookup = facts.with_derived(
            inputs, facts.evaluate_derived_detail(program["program_document"], registry, inputs)
        )
        needed = {
            code
            for code, condition in conditional.items()
            if conditions.evaluate(condition, registry, lookup) == conditions.TRUE
        }
        assert needed <= contents[version_id], (who, sim["outcome"]["survey_code"], needed)
        applying = {s["alias"] for s in sim["expected_sections"] if s["applicability"] == "APPLIES"}
        assert len(applying) >= len(needed), who
    assert seen_surveys == {"PSV_GENERAL", "PSV_ILP_NFTF", "PSV_ENHANCED", "PSV_DETAILED"}


async def test_the_service_follow_up_program_is_untouched_by_the_insurance_corrections(
    api: httpx.AsyncClient, database: Database
) -> None:
    """The same platform, a second program: its surveys were not republished by the insurance
    fixture corrections and still select as before (no program-specific code)."""
    await m3.world(api, database)
    for code in ("SFU_STANDARD", "SFU_PRIORITY"):
        survey = await m2.by_code(api, "survey", code)
        version = await m2.get_version(api, "survey", survey["active_version"]["version_id"])
        codes = {
            s["module"]["module_code"]
            for s in version["definition_document"]["sections"]
            if "module" in s
        }
        assert "PRODUCT_UNDERSTANDING" not in codes
    pv, live = await m3.live_rule_set(api, SFU)
    sim = check(
        await m3.simulate(api, pv, live["version_id"], m3.customer(SFU, "priority")),
        "simulateAssignment",
    )
    assert sim["outcome"]["survey_code"] == "SFU_PRIORITY"

"""Milestone 4 (CP-03I): criteria left open at the end of Milestone 3, at API level.

Covers AC-F005-012 (a)-(e) and AC-F005-015 (every agreed publication-blocking condition and the
legitimate warning exception of owner refinement F-12), AC-F005-012 (d) (test-only compatibility
at the boundaries that can be enforced while `test_only` cannot be false), AC-F005-032 (a
waiting case is re-evaluated with the rules and customer fields of its own, replaced, program
version) and AC-F005-043.

Agreed behaviour (owner decision 3.6, reconciling AC-F005-012, -015, ASN-005, ASN-015, F-12):

| Situation | At Submit | At Publish |
|---|---|---|
| Selectable survey not live yet, acknowledged by the maker | warning ASN-015 | allowed |
| Selectable survey stopped being live after the review | (not yet the case) | blocked, ASN-015 |
| Live survey does not fit the program version | error ASN-005 | blocked, ASN-005 |
| A required test example fails | error ASN-010 | blocked, ASN-010 |
| Test-only survey under a program that is not test-only | error ASN-012 | blocked |
| Malformed document or survey code | error ASN-001 | cannot be reached |
"""

from __future__ import annotations

import copy
import dataclasses
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.clock import FakeClock
from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.modules.configuration import lifecycle
from callbacksurvey.modules.configuration import validation as lint
from callbacksurvey.modules.configuration.lifecycle import RULE_SET, Actor, Context
from tests.support import cp02, cp03, m2, m3
from tests.support.cp02 import staff
from tests.support.cp03 import check
from tests.support.m3 import CHK, MKR, PSV, SFU

pytestmark = pytest.mark.db
SV = m2.SV


async def _pinned_live(api: httpx.AsyncClient, document: dict[str, Any]) -> dict[str, Any]:
    """A survey document whose style and library modules are pinned at their live versions."""
    out = copy.deepcopy(document)
    style = await m2.by_code(api, "profile", out["profile"]["profile_code"])
    out["profile"]["version_no"] = style["active_version"]["version_no"]
    for section in out["sections"]:
        if "module" in section:
            module = await m2.by_code(api, "module", section["module"]["module_code"])
            section["module"]["version_no"] = module["active_version"]["version_no"]
    return out


async def _new_survey(
    api: httpx.AsyncClient, code: str, document: dict[str, Any], program: str
) -> dict[str, Any]:
    draft = await m2.create(api, "survey", code, f"Synthetic survey {code}")
    saved = await m2.save(
        api,
        "survey",
        draft,
        await _pinned_live(api, document),
        reference_program_version_id=await m2.program_version_id(api, program),
    )
    report = await m2.validate(api, "survey", saved["version_id"])
    assert report["error_count"] == 0, report["findings"]
    return await m2.release(api, "survey", saved)


async def _approved(api: httpx.AsyncClient, draft: dict[str, Any]) -> dict[str, Any]:
    pending = await cp03.submit(api, draft, base=cp03.RS)
    r = await cp03.approve(api, pending, base=cp03.RS)
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


async def _blocked(api: httpx.AsyncClient, approved: dict[str, Any], code: str) -> None:
    """Publishing is refused with the cause, and nothing changes."""
    r = await cp03.publish(api, approved, base=cp03.RS)
    assert r.status_code == 409, r.text
    problem = r.json()
    assert problem["code"] == "PUBLISH_BLOCKED"
    assert code in problem["detail"].split()
    r = await api.get(f"{cp03.RS}/{approved['version_id']}", headers=staff(MKR))
    assert check(r, "getRuleSetVersion")["state"] == "APPROVED"


async def _states(database: Database, program_version_id: str) -> list[str]:
    async with database.session() as s:
        rows = await s.execute(
            text(
                "SELECT state FROM assignment_rule_versions "
                "WHERE program_version_id = :p ORDER BY version_no"
            ),
            {"p": program_version_id},
        )
        return [str(r[0]) for r in rows]


def _example(scenario_id: str, variables: dict[str, Any], expected: dict[str, Any]) -> Any:
    return {
        "scenario_id": scenario_id,
        "name": scenario_id.replace("-", " ").capitalize(),
        "variables": variables,
        "requested_survey_code": None,
        "expected": expected,
    }


async def test_a_survey_that_is_not_live_yet_is_a_warning_and_a_failing_example_blocks(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-012 (a), (b), AC-F005-015, AC-F005-043 (F-12). A rule may select a survey nobody
    has published yet: warning `ASN-015`, acknowledged, in the release evidence, and the rule set
    goes live; its cases wait. Once the survey is live, an approved rule set whose test example
    still says "waits" no longer passes, and publishing that rule set is refused."""
    await m3.world(api, database)
    pv, draft = await m3.new_rule_draft(api, PSV)
    document = copy.deepcopy(draft["rule_document"])
    document["allowed_survey_codes"].append("PSV_FUTURE")
    document["rules"].append(
        {
            "rule_id": "remote-sale",
            "name": "Any other remote sale",
            "priority": 50,
            "enabled": True,
            "on_unknown": "BLOCK",
            "when": {"fact": "input:/policy/sales_channel", "op": "eq", "value": "NFTF"},
            "then": {"survey_code": "PSV_FUTURE"},
        }
    )
    remote = m3.customer(PSV, "ordinary-sale")
    remote["policy"]["sales_channel"] = "NFTF"
    wanted = {"outcome": "ASSIGNED", "survey_code": "PSV_FUTURE", "pending_reason": None}
    scenarios = [*draft["test_scenarios"], _example("other-remote-sale", remote, wanted)]
    draft = await m3.save_rules(api, draft, document, scenarios)
    report = await m3.validate_rules(api, draft["version_id"])
    assert not [f for f in report["findings"] if f["severity"] == "E"], report["findings"]
    warning = next(f for f in report["findings"] if f["code"] == "ASN-015")
    assert (warning["severity"], warning["params"]["survey_code"]) == ("W", "PSV_FUTURE")
    # The example states the survey the rules should select; it passes, and says the survey is
    # not live, so a case would wait.
    result = next(r for r in report["scenario_results"] if r["scenario_id"] == "other-remote-sale")
    assert (result["passed"], result["survey_status"]) == (True, "NOT_LIVE")
    assert result["logical"]["survey_code"] == "PSV_FUTURE"
    assert result["actual"]["pending_reason"] == "NO_ACTIVE_SURVEY_VERSION"
    # Not accepted silently: the maker has to acknowledge it.
    r = await api.post(
        f"{cp03.RS}/{draft['version_id']}/submit",
        headers=staff(MKR),
        json={
            "expected_row_version": draft["row_version"],
            "change_note": "Synthetic change for a test",
            "acknowledged_warnings": [],
        },
    )
    assert (r.status_code, r.json()["code"]) == (409, "WARNINGS_NOT_ACKNOWLEDGED")
    pending = await cp03.submit(api, draft, base=cp03.RS)
    r = await api.get(f"{cp03.REVIEWS}/{pending['current_review_id']}", headers=staff(CHK))
    evidence = check(r, "getConfigurationReview")["evidence"]
    seen = [f for f in evidence["validation_report"]["findings"] if f["code"] == "ASN-015"]
    assert [(f["acknowledged"], f["params"]["survey_code"]) for f in seen] == [(True, "PSV_FUTURE")]
    r = await cp03.approve(api, pending, base=cp03.RS)
    assert r.status_code == 200, r.text
    r = await cp03.publish(api, r.json(), base=cp03.RS)
    assert r.status_code == 200, r.text  # the legitimate warning exception
    assert (await _states(database, pv)).count("ACTIVE") == 1
    r = await m3.intake(api, PSV, remote, "M4-future-1")
    assert r.status_code == 201, r.text
    waiting = await m3.case(api, r.json()["case_id"])
    assert (waiting["status"], waiting["assignment_reason"]) == (
        "PENDING_ASSIGNMENT",
        "NO_ACTIVE_SURVEY_VERSION",
    )

    # A later version whose example says "this customer waits because the survey is not live".
    _pv, again = await m3.new_rule_draft(api, PSV)
    waits = {
        "outcome": "PENDING",
        "survey_code": None,
        "pending_reason": "NO_ACTIVE_SURVEY_VERSION",
    }
    tests = [*again["test_scenarios"], _example("remote-sale-waits", remote, waits)]
    again = await m3.save_rules(api, again, again["rule_document"], tests)
    approved = await _approved(api, again)
    # The survey is now written and published...
    await _new_survey(api, "PSV_FUTURE", m2.example("survey.PSV_GENERAL.selection.json"), PSV)
    # ...so that example no longer describes what happens: publishing is refused.
    await _blocked(api, approved, "ASN-010")
    assert (await _states(database, pv)).count("ACTIVE") == 1
    # Publishing never assigns: the waiting case is still waiting (RS-5).
    assert (await m3.case(api, waiting["case_id"]))["status"] == "PENDING_ASSIGNMENT"
    # New requests of the live rule set now receive the survey.
    r = await m3.intake(api, PSV, remote, "M4-future-2")
    ready = await m3.case(api, r.json()["case_id"])
    assert (ready["status"], ready["assignment"]["survey_code"]) == ("READY", "PSV_FUTURE")


async def test_a_survey_withdrawn_after_the_review_blocks_publishing(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-015 (a) as reconciled with F-12: a selectable survey with no live version is
    accepted only as a reviewed, acknowledged warning. One that stopped being live after the
    checker's review was never reviewed in that state, so the rule set does not go live."""
    await m3.world(api, database)
    pv, draft = await m3.new_rule_draft(api, PSV)
    extra = copy.deepcopy(draft["test_scenarios"][0])
    extra.update(scenario_id="one-more-example", name="One more example")
    draft = await m3.save_rules(
        api, draft, draft["rule_document"], [*draft["test_scenarios"], extra]
    )
    approved = await _approved(api, draft)
    survey = await m2.by_code(api, "survey", "PSV_ENHANCED")
    live = await m2.get_version(api, "survey", survey["active_version"]["version_id"])
    r = await api.post(
        f"{SV}/{live['version_id']}/withdraw",
        headers=staff(CHK),
        json={
            "expected_row_version": live["row_version"],
            "reason_code": "INCORRECT_CONTENT",
            "comment": "Synthetic withdrawal for a test",
        },
    )
    assert r.status_code == 200, r.text
    await _blocked(api, approved, "ASN-015")
    assert (await _states(database, pv)).count("ACTIVE") == 1


async def test_a_live_survey_that_no_longer_fits_the_program_blocks_publishing(
    api: httpx.AsyncClient, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-F005-012 (c) and AC-F005-015 (b). A live survey that needs customer fields the program
    does not have is an error at Submit, through the API. Publish runs the same check again at
    that moment. Both synthetic programs require verification by one of their own customer
    fields, so no survey that can be published fits one of them and later stops fitting it; the
    change is therefore introduced where the check reads it (one function), and everything else,
    including the refusal and the unchanged state, is the real Publish command."""
    await m3.world(api, database)
    # At Submit: a survey written for the other program is refused, by name and field.
    pv, draft = await m3.new_rule_draft(api, PSV)
    document = copy.deepcopy(draft["rule_document"])
    document["allowed_survey_codes"].append("SFU_STANDARD")
    unfit = await m3.save_rules(api, draft, document, draft["test_scenarios"])
    report = await m3.validate_rules(api, unfit["version_id"])
    error = next(f for f in report["findings"] if f["code"] == "ASN-005")
    assert (error["severity"], error["params"]["survey_code"]) == ("E", "SFU_STANDARD")
    assert error["params"]["fact"].startswith("input:/")
    r = await api.post(
        f"{cp03.RS}/{unfit['version_id']}/submit",
        headers=staff(MKR),
        json={
            "expected_row_version": unfit["row_version"],
            "change_note": "Synthetic change for a test",
            "acknowledged_warnings": await cp03.acks(api, cp03.RS, unfit["version_id"]),
        },
    )
    assert (r.status_code, r.json()["code"]) == (409, "VALIDATION_BLOCKED")
    # At Publish: an approved, sound version; then one of its surveys stops fitting.
    extra = copy.deepcopy(draft["test_scenarios"][0])
    extra.update(scenario_id="one-more-example", name="One more example")
    sound = await m3.save_rules(
        api, unfit, draft["rule_document"], [*draft["test_scenarios"], extra]
    )
    approved = await _approved(api, sound)
    reads = lifecycle._incompatible_surveys

    async def no_longer_fits(session: Any, loc: Any) -> dict[str, str]:
        return {**await reads(session, loc), "PSV_ENHANCED": "input:/policy/product_type:missing"}

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_incompatible_surveys", no_longer_fits)
        await _blocked(api, approved, "ASN-005")
    assert (await _states(database, pv)).count("ACTIVE") == 1
    # Without that change the same approved version goes live: the block was the check.
    r = await cp03.publish(api, approved, base=cp03.RS)
    assert r.status_code == 200, r.text
    states = await _states(database, pv)
    assert states.count("ACTIVE") == 1
    assert states[-1] == "ACTIVE"


async def test_malformed_targets_and_test_only_surveys_are_errors(
    api: httpx.AsyncClient, database: Database, api_settings: Settings
) -> None:
    """AC-F005-012 (d), (e). A malformed survey code is `ASN-001`. `test_only` cannot be false
    for any stored version (no writable field in the contract; database check, covered by
    `tests/integration/db/test_cp03_schema.py`), so the rule "a program that is not test-only
    may not select a test-only survey" (`ASN-012`) is demonstrated where it is enforced: in the
    one validation pipeline that Submit and Publish both run, fed with the stored rule set and
    told the program is not test-only. No stored row is altered."""
    await m3.world(api, database)
    _pv, draft = await m3.new_rule_draft(api, PSV)
    document = copy.deepcopy(draft["rule_document"])
    document["allowed_survey_codes"].append("not a survey code")
    draft = await m3.save_rules(api, draft, document, draft["test_scenarios"])
    report = await m3.validate_rules(api, draft["version_id"])
    assert {(f["code"], f["severity"]) for f in report["findings"]} == {("ASN-001", "E")}
    r = await api.post(
        f"{cp03.RS}/{draft['version_id']}/submit",
        headers=staff(MKR),
        json={
            "expected_row_version": draft["row_version"],
            "change_note": "Synthetic change for a test",
            "acknowledged_warnings": [],
        },
    )
    assert (r.status_code, r.json()["code"]) == (409, "VALIDATION_BLOCKED")
    # The contract offers no way to turn the flag off.
    r = await api.put(
        f"{cp03.RS}/{draft['version_id']}",
        headers=staff(MKR),
        json={
            "expected_row_version": draft["row_version"],
            "rule_document": draft["rule_document"],
            "test_scenarios": draft["test_scenarios"],
            "test_only": False,
        },
    )
    assert r.status_code == 422
    # The check itself, on the live rule set as stored.
    _pv, live = await m3.live_rule_set(api, PSV)
    org_id, writer = await cp02.org_writer(database, api_settings)
    async with database.session() as s:
        loc = await lifecycle.locate(s, org_id, RULE_SET, uuid.UUID(live["version_id"]))
        assert loc is not None
        ctx = Context(
            session=s,
            organisation_id=org_id,
            actor=Actor("SYSTEM", "system:test"),
            writer=writer,
            now=FakeClock().now(),
            specs_path=api_settings.callbacksurvey_specs_path,
        )
        stored = await lifecycle.rule_set_input(ctx, loc)
    assert stored.program_test_only is True
    assert not [f for f in lint.validate_rule_set(stored) if f.code == "ASN-012"]
    not_test_only = dataclasses.replace(stored, program_test_only=False)
    refused = [f for f in lint.validate_rule_set(not_test_only) if f.code == "ASN-012"]
    assert {f.severity for f in refused} == {"E"}
    assert {str(f.params["survey_code"]) for f in refused} == set(
        live["rule_document"]["allowed_survey_codes"]
    )


async def test_a_waiting_case_is_never_evaluated_with_a_newer_program_version(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F005-032 (RS-2, RS-7; ADR-006). A case waits under program version A. Version B is
    then published with a customer field A does not have, made required, and its own rules; the
    survey is republished needing that field. Re-checking the case uses A's rules and A's
    customer fields only: the survey no longer fits A, so the case keeps waiting and says why;
    a supervisor cannot choose that survey either; no row of the case refers to B. With no live
    rule set for A (fixture), the case waits with that reason."""
    await m3.world(api, database)
    old_pv, old_rules = await m3.live_rule_set(api, SFU)
    standard = await m2.by_code(api, "survey", "SFU_STANDARD")
    held_version = standard["active_version"]["version_id"]
    hold = {"reason_code": "SYNTHETIC_TEST", "comment": "Synthetic hold for a test"}
    r = await api.post(f"{SV}/{held_version}/hold", headers=staff(CHK), json=hold)
    assert r.status_code == 200, r.text
    r = await m3.intake(api, SFU, m3.customer(SFU, "satisfaction-topic"), "M4-pin-1")
    assert r.status_code == 201, r.text
    case_id = r.json()["case_id"]
    r = await m3.intake(api, SFU, m3.customer(SFU, "no-match"), "M4-pin-2")
    other_id = r.json()["case_id"]
    assert (await m3.case(api, case_id))["assignment_reason"] == "SURVEY_VERSION_ON_HOLD"

    # Program version B: a new required customer field, and its own (carried) rules.
    program_draft = await cp03.draft_from_live(api, SFU)
    body = cp03.with_field(program_draft, "contact_window", cp03.OPTIONAL_FIELD)
    body["input_schema"]["required"] = [
        *body["input_schema"].get("required", []),
        "contact_window",
    ]
    saved = await cp03.save(api, program_draft, body)
    r = await api.get(f"{cp03.RS}/{saved['bundled_rule_set']['version_id']}", headers=staff(MKR))
    carried = check(r, "getRuleSetVersion")
    tests = copy.deepcopy(carried["test_scenarios"])
    for sc in tests:
        sc["variables"]["contact_window"] = "MORNING"
    await m3.save_rules(api, carried, carried["rule_document"], tests)
    r = await api.get(f"{cp03.PV}/{saved['version_id']}", headers=staff(MKR))
    pending = await cp03.submit(api, check(r, "getProgramVersion"))
    r = await cp03.approve(api, pending)
    assert r.status_code == 200, r.text
    r = await cp03.publish(api, r.json())
    assert r.status_code == 200, r.text
    new_pv, new_rules = await m3.live_rule_set(api, SFU)
    assert new_pv != old_pv
    assert new_rules["version_id"] != old_rules["version_id"]

    # The survey is republished in a form that needs the new field.
    survey_draft = await m2.new_draft(api, "survey", "SFU_STANDARD")
    changed = copy.deepcopy(survey_draft["definition_document"])
    closing = changed["sections"].pop()
    changed["sections"] += [
        m2.inline(
            "contact_window",
            m2.question("window_suits", required=False, on_decline="CONTINUE"),
            applicable_if={"fact": "input:/contact_window", "op": "eq", "value": "MORNING"},
        ),
        closing,
    ]
    saved_survey = await m2.save(
        api, "survey", survey_draft, changed, reference_program_version_id=new_pv
    )
    report = await m2.validate(api, "survey", saved_survey["version_id"])
    assert report["error_count"] == 0, report["findings"]
    await m2.release(api, "survey", saved_survey)

    # Re-checking the waiting case: A's rules, A's customer fields, and the survey does not fit.
    r = await m3.assign(api, case_id, "REEVALUATE", "RULES_PUBLISHED")
    assert r.status_code == 200, r.text
    result = check(r, "assignCase")
    assert result["case"]["status"] == "PENDING_ASSIGNMENT"
    assert result["case"]["program_version_id"] == old_pv
    decision = result["decision"]
    assert decision["program_version_id"] == old_pv
    assert decision["rule_set_version_id"] == old_rules["version_id"]
    assert decision["outcome"]["pending_reason"] == "SURVEY_INCOMPATIBLE_WITH_CASE_PROGRAM"
    assert decision["outcome"]["pending_reason"] != "EVALUATION_ERROR"  # the snapshot fits A
    r = await m3.assign(api, case_id, "SELECT_SURVEY", survey_code="SFU_STANDARD")
    assert r.status_code == 422
    assert r.json()["errors"][0]["code"] == "survey_not_permitted"
    # A new request under B (with the new field) receives the republished survey.
    fresh = m3.customer(SFU, "satisfaction-topic")
    fresh["contact_window"] = "MORNING"
    r = await m3.intake(api, SFU, fresh, "M4-pin-3")
    assert r.status_code == 201, r.text
    ready = await m3.case(api, r.json()["case_id"])
    assert (ready["status"], ready["program_version_id"]) == ("READY", new_pv)
    # ...and a request without it is refused by B's customer fields, as it should be.
    r = await m3.intake(api, SFU, m3.customer(SFU, "satisfaction-topic"), "M4-pin-4")
    assert r.status_code == 422

    # No live rule set for A (fixture: the state a retired rule set has).
    async with database.unit_of_work() as s:
        await s.execute(
            text("UPDATE assignment_rule_versions SET state = 'ARCHIVED' WHERE id = :i"),
            {"i": old_rules["version_id"]},
        )
    r = await m3.assign(api, other_id, "REEVALUATE", "RULES_PUBLISHED")
    assert r.status_code == 200, r.text
    result = check(r, "assignCase")
    assert result["case"]["status"] == "PENDING_ASSIGNMENT"
    assert result["decision"]["outcome"]["pending_reason"] == "NO_ACTIVE_RULE_SET"
    assert result["decision"]["program_version_id"] == old_pv
    r = await m3.assign(api, other_id, "SELECT_SURVEY", survey_code="SFU_PRIORITY")
    assert r.status_code == 422
    # In no variant does a row of either case refer to program version B.
    async with database.session() as s:
        for table in ("assignment_decisions", "case_assignments"):
            rows = await s.execute(
                text(
                    f"SELECT DISTINCT program_version_id::text FROM {table} "  # noqa: S608
                    "WHERE case_id IN (:a, :b)"
                ),
                {"a": case_id, "b": other_id},
            )
            assert {str(row[0]) for row in rows} <= {old_pv}, table
        pinned = await s.execute(
            text(
                "SELECT DISTINCT program_version_id::text FROM callback_cases WHERE id IN (:a, :b)"
            ),
            {"a": case_id, "b": other_id},
        )
        assert {str(row[0]) for row in pinned} == {old_pv}

"""Covers the backend part of AC-F006-045, 047, 053, 067 and 069 for the Conversation Playground
(CP-04 Milestone 3) and the owner's Milestone 2 closure decision M2-F2:

- `listSurveyTestCustomers`: the saved synthetic customers a tester can choose, by name and a few
  permitted values; tiers, scope and what is never exposed;
- the conversation so far (`transcript`), progress part by part (`progress.steps`) and the name of
  the synthetic customer (`customer`), all rebuilt by the backend from the stored run, so a
  reloaded page needs to remember nothing;
- repeating a test with the same synthetic customer (`customer.same_as_test_id`);
- unresolved applicability kept apart from "not needed" in the path of a test.

Synthetic data only. No model is called."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from tests.integration.conversation.test_api import (
    ADMIN,
    ANSWERS,
    BASE,
    ENG,
    MKR,
    MKR_MY,
    OPERATIONAL,
    OPS,
    SUP,
    SV,
    check,
    count,
    rows,
    start,
    turn,
    world,
)
from tests.support import m2, m3
from tests.support.cp02 import staff
from tests.support.cp04 import CU_C, CU_D

pytestmark = pytest.mark.db
SFU, PSV = "SERVICE_FOLLOW_UP", "POST_SALE_VERIFICATION"


async def customers(api: httpx.AsyncClient, version_id: str, who: str = MKR) -> httpx.Response:
    return await api.get(f"{SV}/{version_id}/test-customers", headers=staff(who))


def leaf_values(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [v for child in value.values() for v in leaf_values(child)]
    if isinstance(value, list):
        return [v for child in value for v in leaf_values(child)]
    return [str(value)]


async def test_saved_synthetic_customers_are_listed_by_name_with_permitted_values_only(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Owner decision M2-F2. The existing saved examples, nothing else; no new store."""
    versions = await world(api, database)
    before = await rows(database, (*OPERATIONAL, "survey_runs"))
    r = await customers(api, versions["SFU_STANDARD"])
    listed = check(r, "listSurveyTestCustomers")
    saved = m3.scenarios(SFU)
    assert {i["saved_example_id"] for i in listed["items"]} == set(saved)
    assert {i["label"] for i in listed["items"]} == {s["name"] for s in saved.values()}
    assert listed["survey"]["title"] == "Service follow-up — standard (synthetic)"
    assert listed["survey"]["operational_use"] == "AVAILABLE"
    assert listed["program"]["title"]
    # the example survey selection gives this survey comes first
    assert listed["items"][0]["selects_this_survey"] is True
    assert [i["selects_this_survey"] for i in listed["items"]] == sorted(
        (i["selects_this_survey"] for i in listed["items"]), reverse=True
    )
    # Business labels, never a personal field or the field verification is checked against.
    body = r.text
    for scenario in saved.values():
        assert scenario["variables"]["customer"]["display_name"] not in body
    labels = {p["label"] for i in listed["items"] for p in i["preview"]}
    assert "Display name" not in labels
    assert {"Category", "Topics"} <= labels
    assert all(len(i["preview"]) <= 6 for i in listed["items"])
    for word in ("input:", "scenario", "variables", "expected", "rule_id", "step:", "PII"):
        assert word not in body, word
    # The insurance surveys: whatever a verification question compares is never previewed.
    for code in ("PSV_ILP_NFTF", "PSV_GENERAL"):
        r = await customers(api, versions[code])
        page = check(r, "listSurveyTestCustomers")
        assert {i["saved_example_id"] for i in page["items"]} == set(m3.scenarios(PSV))
        canonical = (
            await api.get(f"{SV}/{versions[code]}/workflow-snapshot", headers=staff(ENG))
        ).json()["snapshot"]
        compared = [
            f
            for f in canonical["fields"]
            if "COMPARISON" in f["used_for"] or f["exposure"] == "BACKEND_ONLY"
        ]
        assert compared
        shown = {p["label"] for i in page["items"] for p in i["preview"]}
        assert not shown & {f["label"] for f in compared}
        for scenario in m3.scenarios(PSV).values():
            assert scenario["variables"]["customer"]["name"] not in r.text
        expected = {
            sid for sid, s in m3.scenarios(PSV).items() if s["expected"]["survey_code"] == code
        }
        assert {i["saved_example_id"] for i in page["items"] if i["selects_this_survey"]} == (
            expected
        )
    # Reading the list creates nothing: no test, nothing operational.
    assert await rows(database, (*OPERATIONAL, "survey_runs")) == before
    # Every listed example starts a test, and the test names its customer by the example.
    for item in listed["items"][:2]:
        r = await api.post(
            BASE,
            headers=staff(MKR),
            json={
                "survey_version_id": versions["SFU_STANDARD"],
                "customer": {"saved_example_id": item["saved_example_id"]},
            },
        )
        assert check(r, "startConversationTest")["customer"] == {"label": item["label"]}
    entered = check(await start(api, versions["SFU_STANDARD"], CU_C), "startConversationTest")
    assert entered["customer"] == {"label": "Entered for this test"}


async def test_saved_customer_list_tiers_scope_and_untestable_versions(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F006-044 for the new operation: Test tier, in scope; nothing leaks through a refusal."""
    versions = await world(api, database)
    sfu = versions["SFU_STANDARD"]
    denied = "SELECT count(*) FROM audit_events WHERE action = 'access.denied'"
    was = await count(database, denied)
    for who in (SUP, ADMIN):  # survey.read only; config.admin only
        r = await customers(api, sfu, who)
        assert (r.status_code, r.json()["code"]) == (403, "PERMISSION_DENIED"), who
        assert "items" not in r.json()
    assert await count(database, denied) == was + 2
    r = await customers(api, sfu, MKR_MY)  # a maker of another market
    assert (r.status_code, r.json()["code"]) == (404, "NOT_FOUND")
    r = await api.get(f"{SV}/{sfu}/test-customers")
    assert r.status_code == 401
    for who in (MKR, OPS, ENG):
        assert (await customers(api, sfu, who)).status_code == 200, who
    r = await api.get(
        f"{SV}/{sfu}/test-customers",
        headers=staff(MKR),
        params={"program_version_id": "00000000-0000-4000-8000-000000000001"},
    )
    assert (r.status_code, check(r, "listSurveyTestCustomers")["code"]) == (
        422,
        "VALIDATION_FAILED",
    )
    # A valid draft lists the same examples; a draft with a validation error says it cannot be
    # tested instead of offering customers for it.
    draft = await m2.new_draft(api, "survey", "SFU_STANDARD")
    page = check(await customers(api, draft["version_id"]), "listSurveyTestCustomers")
    assert page["survey"]["operational_use"] == "NOT_PUBLISHED"
    assert page["survey"]["status_label"] == "Draft"
    assert {i["saved_example_id"] for i in page["items"]} == set(m3.scenarios(SFU))
    bad = m2.clone(draft["definition_document"])
    next(s for s in bad["sections"] if "module" in s)["module"]["version_no"] = 99
    draft = await m2.save(api, "survey", draft, bad)
    r = await customers(api, draft["version_id"])
    assert (r.status_code, check(r, "listSurveyTestCustomers")["code"]) == (
        409,
        "SURVEY_NOT_TESTABLE",
    )
    # A version on hold can still be tested: its customers are listed, with the notice value.
    hold = await api.post(
        f"{SV}/{sfu}/hold",
        headers=staff("checker"),
        json={"reason_code": "DEFECT_FOUND", "comment": "Synthetic hold for a test"},
    )
    assert hold.status_code == 200, hold.text
    held = check(await customers(api, sfu), "listSurveyTestCustomers")
    assert held["survey"]["operational_use"] == "ON_HOLD"
    assert held["items"]


async def test_the_conversation_so_far_progress_and_repeating_with_the_same_customer(
    api: httpx.AsyncClient, database: Database
) -> None:
    """The page keeps nothing: what was said, where the test is and who the customer is all
    come from the stored run (AC-F006-037 recovery, seen through the API)."""
    versions = await world(api, database)
    test = check(await start(api, versions["SFU_STANDARD"], CU_C), "startConversationTest")
    steps = test["progress"]["steps"]
    assert [s["title"] for s in steps] == [
        "Greeting and introduction",
        "Opening check (synthetic)",
        "Customer verification",
        "Service satisfaction (synthetic)",
        "Next steps",
        "Closing question (synthetic)",
        "Closing",
    ]
    assert [s["status"] for s in steps] == ["CURRENT", *["UPCOMING"] * 6]
    opening = test["transcript"]
    assert {e["who"] for e in opening} == {"ASSISTANT"}
    assert {e["group"] for e in opening} == {"Greeting and introduction"}
    assert [e["text"] for e in opening] == [t["text"] for t in test["assistant_turns"]]
    assert sum(1 for e in opening if e.get("exact")) == 2
    seen = [test]
    for title, value in ANSWERS[:5]:
        assert test["current_question"]["title"] == title
        test = await turn(api, test, kind="ANSWER", value=value)
        seen.append(test)
    # A reloaded page: the same conversation, from the server alone.
    again = check(
        await api.get(f"{BASE}/{test['test_id']}", headers=staff(MKR)), "getConversationTest"
    )
    assert again["transcript"] == test["transcript"]
    assert again["progress"] == test["progress"]
    assert again["turn_token"] == test["turn_token"]
    assert again["current_question"] == test["current_question"]
    said = test["transcript"]
    customer = [e for e in said if e["who"] == "CUSTOMER"]
    assert [e["text"] for e in customer] == [
        "Agrees to continue now",
        "Yes",
        "Checked privately",
        "No",
        "4",
    ]
    assert customer[2] == {
        "who": "CUSTOMER",
        "text": "Checked privately",
        "checked_privately": True,
        "group": "Customer verification",
    }
    assert "Nur Aisyah" not in json.dumps(seen, ensure_ascii=False)  # Q4-13
    # Greeting and verification are in the story once: nothing is repeated by a reload.
    texts = [e["text"] for e in said if e["who"] == "ASSISTANT"]
    assert len(texts) == len(set(texts))
    asked = [e["question"] for e in said if e.get("question")]
    assert asked == [title for title, _ in ANSWERS[1:6]]
    by_title = {s["title"]: s for s in test["progress"]["steps"]}
    verification = by_title["Customer verification"]
    assert (verification["status"], verification["detail"]) == ("DONE", "Verified")
    # Said apart from the part being finished (Milestone 3 closure): the result of the check.
    assert verification["verification"] == "PASSED"
    service = by_title["Service satisfaction (synthetic)"]
    assert service["status"] == "CURRENT"
    assert service["detail"] == "2 answered · 2 still to ask"
    assert service["questions"] == {
        "total": 4,
        "answered": 2,
        "declined": 0,
        "unclear": 0,
        "not_applicable": 0,
        "unresolved": 0,
        "to_ask": 2,
        "mandatory_to_answer": 0,
    }
    # Sections carry an opaque reference; the greeting and the closing are not sections.
    assert "ref" in service
    assert "ref" not in by_title["Closing"]
    assert by_title["Closing"]["status"] == "UPCOMING"
    # A corrected answer: said as a change to a named question, with what it leads to.
    score = next(a for a in test["answered"] if a["question"] == "Satisfaction score")
    test = await turn(api, test, kind="CORRECTION", ref=score["ref"], value=9)
    change = test["transcript"][-1] if test["transcript"][-1]["who"] == "CUSTOMER" else None
    changes = [e for e in test["transcript"] if e.get("kind") == "CORRECTION"]
    assert change is None or change in changes
    assert changes == [
        {
            "who": "CUSTOMER",
            "text": "9",
            "kind": "CORRECTION",
            "question": "Satisfaction score",
            "group": "Service satisfaction (synthetic)",
            "note": "Answer changed. The conversation continues from what now applies",
        }
    ]
    # The issue was not resolved, so "What could be better" still applies after the change.
    assert test["current_question"]["title"] == "What could be better"
    for value in ("Faster replies.", "YES_PHONE", True, "No."):
        test = await turn(api, test, kind="ANSWER", value=value)
    assert test["progress"]["status"] == "ENDED"
    assert {s["status"] for s in test["progress"]["steps"]} == {"DONE"}
    summary = check(
        await api.get(f"{BASE}/{test['test_id']}/summary", headers=staff(MKR)),
        "getConversationTestSummary",
    )
    assert summary["customer"] == {"label": "Entered for this test"}
    # Repeat with the same synthetic customer: nothing is entered again, nothing is returned.
    runs = "SELECT count(*) FROM survey_runs"
    was = await count(database, runs)
    r = await api.post(
        BASE,
        headers=staff(MKR),
        json={
            "survey_version_id": versions["SFU_STANDARD"],
            "customer": {"same_as_test_id": test["test_id"]},
        },
    )
    assert r.status_code == 201, r.text
    repeat = check(r, "startConversationTest")
    assert repeat["test_id"] != test["test_id"]
    assert repeat["customer"] == {"label": "Entered for this test"}
    assert "SR-204518" not in r.text  # the record itself is never sent back
    assert await count(database, runs) == was + 1
    for _title, value in ANSWERS[:3]:
        repeat = await turn(api, repeat, kind="ANSWER", value=value)
    assert repeat["current_question"]["title"] == "Issue resolved"  # the same name verified
    # Only from the caller's own test; two members are refused.
    for who, asked_for in (
        (OPS, {"same_as_test_id": test["test_id"]}),
        (MKR, {"same_as_test_id": "00000000-0000-4000-8000-000000000001"}),
        (MKR, {"same_as_test_id": test["test_id"], "saved_example_id": "priority"}),
    ):
        r = await api.post(
            BASE,
            headers=staff(who),
            json={"survey_version_id": versions["SFU_STANDARD"], "customer": asked_for},
        )
        assert (r.status_code, check(r, "startConversationTest")["code"]) == (
            422,
            "VALIDATION_FAILED",
        ), (who, asked_for)
    assert await count(database, runs) == was + 1
    async with database.session() as s:
        operational = int(await s.scalar(text("SELECT count(*) FROM callback_cases")) or 0)
    assert operational == 0


async def test_events_and_unresolved_applicability_in_the_story_and_the_path(
    api: httpx.AsyncClient, database: Database
) -> None:
    """R4-1 through the API: "could not be decided" is never merged with "not needed"."""
    await world(api, database)
    priority = (await m2.by_code(api, "survey", "SFU_PRIORITY"))["active_version"]["version_id"]
    test = check(await start(api, priority, CU_D), "startConversationTest")  # no previous score
    for value in ("AGREED", True, "Rajesh Kumar", True, 9, "YES_EMAIL"):
        test = await turn(api, test, kind="ANSWER", value=value)
    statuses = {s["title"]: s["status"] for s in test["progress"]["steps"]}
    assert "COULD_NOT_BE_DECIDED" in statuses.values()
    undecided = test["flow_path"]["could_not_be_decided"]
    assert undecided
    assert not set(undecided) & set(test["flow_path"]["not_asked"])
    assert not set(undecided) & set(test["flow_path"]["asked"])
    # An early ending is told as what happened, in the part where it happened.
    other = check(await start(api, priority, CU_D), "startConversationTest")
    other = await turn(api, other, kind="ANSWER", value="AGREED")
    other = await turn(api, other, kind="EVENT", event="OPT_OUT")
    last = [e for e in other["transcript"] if e["who"] == "CUSTOMER"][-1]
    assert last == {
        "who": "CUSTOMER",
        "text": "Asks not to be called again",
        "kind": "EVENT",
        "group": "Opening check (synthetic)",
    }
    assert other["transcript"][-1]["group"] == "How the conversation ended"
    assert {s["status"] for s in other["progress"]["steps"]} == {"DONE", "NOT_REACHED"}
    stopped = check(await start(api, priority, CU_D), "startConversationTest")
    stopped = check(
        await api.post(f"{BASE}/{stopped['test_id']}/end", headers=staff(MKR), json={}),
        "endConversationTest",
    )
    assert stopped["transcript"][-1] == {
        "who": "EVENT",
        "text": "The tester ended the test",
        "group": "Greeting and introduction",
    }
    body = json.dumps([test, other, stopped])
    for word in ("step:", "section:", "handler:", "end:", "STEP_BY_STEP", "Rajesh"):
        assert word not in body, word


async def test_the_routing_picture_marks_not_a_good_time_apart_from_a_refusal(
    api: httpx.AsyncClient, database: Database
) -> None:
    """CP-04 Milestone 2 closure item M2-F4. The Survey Studio routing picture is told which
    route the engine ends as "not a good time", by the same rule the workflow compiler uses;
    the stored graph is unchanged and a refusal is never marked."""
    versions = await world(api, database)
    for code in ("SFU_STANDARD", "PSV_ILP_NFTF"):
        r = await api.get(f"{SV}/{versions[code]}/graph", headers=staff(MKR))
        graph = r.json()
        assert r.status_code == 200, r.text
        stage = {n["node_id"]: n["frame_stage"] for n in graph["nodes"]}
        marked = [e for e in graph["edges"] if e.get("ends_as")]
        assert marked, code
        for e in marked:
            assert (e["ends_as"], e["kind"], e["to"]) == (
                "NOT_AVAILABLE",
                "ROUTE",
                "end:END_REFUSED",
            )
            assert stage[e["from"]] == "OPENING"
        refusals = [e for e in graph["edges"] if e["to"] == "end:END_REFUSED" and e not in marked]
        assert refusals  # the customer does not agree, or declines later: still a refusal
        assert all("ends_as" not in e for e in refusals)
        # The conversation flow of the same version says the same thing in words.
        flow = check(
            await api.get(f"{SV}/{versions[code]}/conversation-flow", headers=staff(MKR)),
            "getSurveyConversationFlow",
        )
        opening = next(s for s in flow["steps"] if s["kind"] == "SECTION")
        goes = [b["goes_to"] for q in opening["steps"] for b in q.get("branches", [])]
        assert goes == ["Ended: not a good time"]
        assert "Ended: customer declined to continue" in flow["endings"]
        assert "Ended: human assistance requested" in flow["endings"]


async def test_a_tester_can_pass_or_fail_verification_without_knowing_the_value_on_file(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Found in the Milestone 3 persona review: with a saved example a tester cannot know the
    verification answer (it is never shown, Q4-13), so verification could only fail. The reply
    `ON_FILE` lets the simulated customer give the answer on file, or a different one; the
    service reads the value and never returns it. It is exactly a `submit_answer` through the
    dispatcher: the comparison and the gate are still the engine's."""
    versions = await world(api, database)
    body = {
        "survey_version_id": versions["SFU_STANDARD"],
        "customer": {"saved_example_id": "satisfaction-topic"},
    }
    secret = m3.scenarios(SFU)["satisfaction-topic"]["variables"]["customer"]["display_name"]
    seen: list[Any] = []
    test = check(await api.post(BASE, headers=staff(MKR), json=body), "startConversationTest")
    test = await turn(api, test, kind="ANSWER", value="AGREED")
    refused = await turn(api, test, kind="ON_FILE", value=True)  # not a verification question
    assert refused["last_reply"]["accepted"] is False
    assert refused["turn_token"] == test["turn_token"]
    test = await turn(api, test, kind="ANSWER", value=True)
    assert test["reply_options"]["checked_privately"] is True
    test = await turn(api, test, kind="ON_FILE", value=True)
    seen.append(test)
    assert test["last_reply"]["accepted"] is True
    assert test["current_question"]["title"] == "Issue resolved"  # verified
    assert [s for s in test["progress"]["steps"] if s.get("detail") == "Verified"]
    assert test["transcript"][-2]["text"] == "Checked privately"
    # A different answer, twice: verification fails and nothing about the matter is said.
    other = check(await api.post(BASE, headers=staff(MKR), json=body), "startConversationTest")
    other = await turn(api, other, kind="ANSWER", value="AGREED")
    other = await turn(api, other, kind="ANSWER", value=True)
    other = await turn(api, other, kind="ON_FILE", value=False)
    seen.append(other)
    assert other["last_reply"]["label"] == "Did not match. The assistant asks again"
    assert other["current_question"]["verification_attempt"] == {"number": 2, "of": 2}
    other = await turn(api, other, kind="ON_FILE", value=False)
    seen.append(other)
    assert other["how_it_ended"] == {
        "label": "Could not verify",
        "completed": False,
        "detail_label": "This is not a completed survey",
    }
    summary = check(
        await api.get(f"{BASE}/{other['test_id']}/summary", headers=staff(MKR)),
        "getConversationTestSummary",
    )
    assert summary["verification"]["label"] == "Could not verify"
    assert summary["customer"] == {"label": "Satisfaction is a topic"}
    everything = json.dumps([seen, summary], ensure_ascii=False)
    assert secret not in everything  # the value on file is never returned, in any response
    assert "A different answer" not in everything
    r = await api.post(
        f"{BASE}/{test['test_id']}/turns",
        headers=staff(MKR),
        json={"turn_token": test["turn_token"], "reply": {"kind": "ON_FILE", "value": "yes"}},
    )
    assert r.status_code == 422

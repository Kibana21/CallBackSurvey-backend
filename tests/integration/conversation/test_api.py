"""Covers AC-F006-033 (mode cannot be set without the advanced permission), 044, 046, 047, 048
(backend part), 049 (backend part), 054, 064 (backend part) and the API part of 061 and 063:
TC-F006-033, 044, 046, 047, 048, 049, 054, 061, 064. The eleven CP-04 staff operations against
the contract: the standard test journey, replies, the three access tiers and test ownership,
the complete workflow reads, delivery modes and budget, drafts and held versions.

Synthetic data only. No model is called: the "assistant" is the engine's approved wording."""

from __future__ import annotations

import copy
import json
import os
import uuid
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from tests.support import cp03, m2, m3, specs
from tests.support.cp02 import source_a, staff
from tests.support.cp04 import CU_A, CU_C
from tests.unit.conversation.test_context import leaks

pytestmark = pytest.mark.db
BASE = "/api/v1/conversation-tests"
SV = "/api/v1/survey-versions"
MKR, MKR_B, MKR_MY, CHK, OPS, SUP, ADMIN, ENG = (
    "maker",
    "maker-b",
    "maker-my",
    "checker",
    "ops",
    "supervisor",
    "platform-admin",
    "engineer",
)
OPERATIONAL = (
    "callback_requests",
    "callback_cases",
    "case_assignments",
    "case_events",
    "outbox_events",
    "call_attempts",
)
SEEN: set[str] = set()
ANSWERS: list[tuple[str, Any]] = [
    ("Customer agrees to continue", "AGREED"),
    ("Good time to talk", True),
    ("Name on the request", "Nur Aisyah Binte Rahman"),
    ("Issue resolved", False),
    ("Satisfaction score", 4),
    ("What could be better", "The refund took three weeks."),
    ("Preferred follow-up", "YES_PHONE"),
    ("Next steps understood", True),
    ("Remaining concerns", "No."),
]


def check(response: httpx.Response, operation_id: str) -> Any:
    """Validate the body against the contract's schema for this operation and status."""
    ops = {op["operationId"]: op for _m, _p, op in specs.operations("CP-04")}
    declared = ops[operation_id]["responses"].get(str(response.status_code))
    assert declared is not None, (operation_id, response.status_code, response.text[:300])
    components = specs.openapi()["components"]
    if "$ref" in declared:
        declared = components["responses"][declared["$ref"].split("/")[-1]]
    content = declared.get("content", {})
    media = content.get("application/json") or content.get("application/problem+json")
    body = response.json()
    jsonschema.Draft202012Validator(
        {"components": components, **media["schema"]}, format_checker=jsonschema.FormatChecker()
    ).validate(body)
    if response.status_code < 300:
        assert response.headers["cache-control"] == "no-store"
        SEEN.add(operation_id)
    return body


async def world(api: httpx.AsyncClient, database: Database) -> dict[str, str]:
    """The CP-03 world, plus one person who holds both the Test and the Advanced tier."""
    await m3.world(api, database)
    settings = api.app.state.settings  # type: ignore[attr-defined]
    await cp03.grant(database, settings, ENG, "PLATFORM_ADMIN", None)
    await cp03.grant(database, settings, ENG, "OPERATIONS_OFFICER", ("SG",))
    out = {}
    for code in ("SFU_STANDARD", "PSV_ILP_NFTF", "PSV_GENERAL"):
        survey = await m2.by_code(api, "survey", code)
        out[code] = survey["active_version"]["version_id"]
    return out


async def start(
    api: httpx.AsyncClient, version_id: str, customer: Any, who: str = MKR, **extra: Any
) -> httpx.Response:
    body = {"survey_version_id": version_id, "customer": {"variables": customer}, **extra}
    return await api.post(BASE, headers=staff(who), json=body)


async def turn(api: httpx.AsyncClient, test: dict[str, Any], who: str = MKR, **reply: Any) -> Any:
    r = await api.post(
        f"{BASE}/{test['test_id']}/turns",
        headers=staff(who),
        json={"turn_token": test["turn_token"], "reply": reply},
    )
    return check(r, "sendCustomerTurn")


async def count(database: Database, sql: str, **params: Any) -> int:
    async with database.session() as s:
        return int(await s.scalar(text(sql), params) or 0)


async def rows(database: Database, tables: tuple[str, ...]) -> dict[str, int]:
    return {t: await count(database, f"SELECT count(*) FROM {t}") for t in tables}  # noqa: S608


async def test_standard_journey_needs_only_the_survey_and_the_customer(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F006-054, 047, 046: two members start a test; plain labels; nothing operational."""
    versions = await world(api, database)
    before = await rows(database, OPERATIONAL)
    r = await start(api, versions["SFU_STANDARD"], CU_C)
    assert r.status_code == 201, r.text
    test = check(r, "startConversationTest")
    assert test["survey"] == {
        "survey_id": test["survey"]["survey_id"],  # for links only; never displayed
        "survey_version_id": versions["SFU_STANDARD"],
        "title": "Service follow-up — standard (synthetic)",
        "version_no": 1,
        "status_label": "Published",
        "test_only": True,
        "operational_use": "AVAILABLE",
    }
    assert test["simulation"]["kind"] == "TEXT_SIMULATION"
    assert test["assistant_turns"][0]["text"].startswith("Hello, this is")
    assert sum(1 for t in test["assistant_turns"] if t.get("exact")) == 2  # the two disclosures
    assert "advanced" not in test
    assert test["reply_options"]["kind"] == "CHOICE"
    assert "NOT_AVAILABLE" in test["reply_options"]["other_replies"]
    shown = [test]
    for title, value in ANSWERS:
        assert test["current_question"]["title"] == title
        test = await turn(api, test, kind="ANSWER", value=value)
        assert test["last_reply"]["accepted"] is True, (title, test["last_reply"])
        shown.append(test)
    assert test["progress"]["status"] == "ENDED"
    assert test["how_it_ended"] == {
        "label": "Completed",
        "completed": True,
        "detail_label": "Test conversation completed",
    }
    assert "reply_options" not in test
    # No state id, status code for display, hash or verification answer in what the tester sees.
    everything = json.dumps(shown, ensure_ascii=False)
    for word in ("step:", "gate:", "section:", "end:", "snapshot", "STEP_BY_STEP", "Nur Aisyah"):
        assert word not in everything, word
    assert "Your request SR-204518 was closed on 18 December 2026." in everything
    summary = check(
        await api.get(f"{BASE}/{test['test_id']}/summary", headers=staff(MKR)),
        "getConversationTestSummary",
    )
    asked = {q["question"]: q for q in summary["questions_asked"]}
    assert asked["Name on the request"]["answer_label"] == "Checked privately"
    assert asked["Name on the request"]["status_label"] == "Answered · matched"
    assert asked["Issue resolved"] == {
        "section": "Service satisfaction (synthetic)",
        "question": "Issue resolved",
        "mandatory": True,
        "answer_label": "No",
        "status": "ANSWERED",
        "status_label": "Answered",
    }
    assert asked["Preferred follow-up"]["answer_label"] == "Yes, by phone"
    assert summary["verification"] == {
        "status": "PASSED",
        "label": "Verified",
        "attempts_used": 1,
        "attempts_allowed": 2,
    }
    assert summary["not_needed"] == []
    assert summary["could_not_be_decided"] == []
    assert summary["mandatory_outstanding"] == []
    assert summary["evidence"]["label"] == "Not required for the questions asked"
    assert "Nur Aisyah" not in json.dumps(summary)
    listed = check(await api.get(BASE, headers=staff(MKR)), "listConversationTests")
    assert [i["test_id"] for i in listed["items"]] == [test["test_id"]]
    assert listed["items"][0]["how_it_ended_label"] == "Completed"
    again = check(
        await api.get(f"{BASE}/{test['test_id']}", headers=staff(MKR)), "getConversationTest"
    )
    assert again["flow_path"]["asked"] == [title for title, _ in ANSWERS[1:]]
    # stored as the platform default, with nothing operational touched, and audited
    run = uuid.UUID(test["test_id"])
    mode = (
        "SELECT count(*) FROM survey_runs WHERE id = :r AND delivery_mode = 'STEP_BY_STEP' "
        "AND requested_delivery_mode = 'STEP_BY_STEP' AND run_kind = 'PLAYGROUND'"
    )
    assert await count(database, mode, r=run) == 1
    assert await rows(database, OPERATIONAL) == before
    audit = "SELECT count(*) FROM audit_events WHERE action = :a AND entity_ref = :r"
    for action in (
        "conversation.run.started",
        "conversation.run.ended",
        "conversation.run.viewed_protected",
    ):
        assert await count(database, audit, a=action, r=str(run)) == 1, action


async def test_replies_typed_text_events_corrections_and_idempotent_turns(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F006-045 (backend part), 061: every reply goes through the dispatcher exactly once."""
    versions = await world(api, database)
    test = check(await start(api, versions["SFU_STANDARD"], CU_C), "startConversationTest")
    run = uuid.UUID(test["test_id"])
    first = test
    test = await turn(api, test, kind="TEXT", text="Agrees to continue now")  # an option's label
    assert test["current_question"]["title"] == "Good time to talk"
    # the same reply to the turn that has passed: what it did, with the CURRENT turn
    repeat = await turn(api, first, kind="TEXT", text="Agrees to continue now")
    assert repeat["last_reply"] == {"accepted": True, "label": "Already received", "repeated": True}
    assert repeat["turn_token"] == test["turn_token"]
    # a different reply to the turn that has passed: refused, the current turn is returned
    r = await api.post(
        f"{BASE}/{test['test_id']}/turns",
        headers=staff(MKR),
        json={"turn_token": first["turn_token"], "reply": {"kind": "ANSWER", "value": "REFUSED"}},
    )
    assert r.status_code == 409
    stale = check(r, "sendCustomerTurn")
    assert stale["code"] == "STALE_TURN"
    assert stale["current"]["turn_token"] == test["turn_token"]
    test = await turn(api, test, kind="TEXT", text="  Yes. ")
    assert test["current_question"]["title"] == "Name on the request"
    assert test["reply_options"]["checked_privately"] is True
    assert test["current_question"]["verification_attempt"] == {"number": 1, "of": 2}
    test = await turn(api, test, kind="TEXT", text="Nur Aisyah Binte Rahman")
    assert test["current_question"]["title"] == "Issue resolved"
    # a reply that cannot be an answer is not sent to the engine and changes nothing
    events = "SELECT count(*) FROM survey_run_events WHERE run_id = :r"
    before = await count(database, events, r=run)
    for bad in ("maybe", 7, ["a"]):
        same = await turn(api, test, kind="ANSWER", value=bad)
        assert same["last_reply"] == {
            "accepted": False,
            "reason": "That answer does not fit this question",
        }
        assert same["turn_token"] == test["turn_token"]
    assert await count(database, events, r=run) == before
    unclear = await turn(api, test, kind="TEXT", text="well, you know how it is")
    assert unclear["last_reply"]["label"] == "The assistant asks again"
    assert unclear["current_question"] == {
        "title": "Issue resolved",
        "mandatory": True,
        "clarifications_left": 0,
    }
    test = await turn(api, unclear, kind="TEXT", text="yes")
    test = await turn(api, test, kind="TEXT", text="7")
    assert test["current_question"]["title"] == "Preferred follow-up"  # 7: nothing to improve
    assert [a["question"] for a in test["answered"]] == [
        "Good time to talk",
        "Issue resolved",
        "Satisfaction score",
    ]
    score = next(a for a in test["answered"] if a["question"] == "Satisfaction score")
    refused = await turn(api, test, kind="CORRECTION", ref=score["ref"], value=99)
    assert refused["last_reply"]["accepted"] is False
    test = await turn(api, test, kind="CORRECTION", ref=score["ref"], value=4)
    assert test["last_reply"]["label"].startswith("Answer changed")
    assert test["current_question"]["title"] == "What could be better"  # it applies now
    declined = await turn(api, test, kind="DECLINE")
    assert declined["current_question"]["title"] == "Preferred follow-up"
    ended = await turn(
        api, declined, kind="EVENT", event="CALLBACK_REQUEST", preferred_time_text="after six"
    )
    assert ended["how_it_ended"]["label"] == "Asked to be called back"
    assert ended["how_it_ended"]["completed"] is False
    assert ended["assistant_turns"]  # the callback handler's wording
    r = await api.post(
        f"{BASE}/{test['test_id']}/turns",
        headers=staff(MKR),
        json={"turn_token": ended["turn_token"], "reply": {"kind": "DECLINE"}},
    )
    assert (r.status_code, check(r, "sendCustomerTurn")["code"]) == (409, "TEST_ENDED")
    summary = check(
        await api.get(f"{BASE}/{test['test_id']}/summary", headers=staff(MKR)),
        "getConversationTestSummary",
    )
    changed = next(q for q in summary["questions_asked"] if q["question"] == "Satisfaction score")
    assert (changed["answer_label"], "changed_label" in changed) == ("4", True)
    assert summary["requests"] == ["Asked to be called back. Nothing was booked or promised"]
    assert summary["how_it_ended"]["detail_label"] == "This is not a completed survey"
    # ending: by the tester, and unavailability is never worded as a refusal
    other = check(await start(api, versions["SFU_STANDARD"], CU_C), "startConversationTest")
    stopped = check(
        await api.post(f"{BASE}/{other['test_id']}/end", headers=staff(MKR), json={}),
        "endConversationTest",
    )
    assert stopped["how_it_ended"]["label"] == "Ended by the tester"
    twice = check(
        await api.post(f"{BASE}/{other['test_id']}/end", headers=staff(MKR), json={}),
        "endConversationTest",
    )
    assert twice["turn_token"] == stopped["turn_token"]
    busy = check(await start(api, versions["SFU_STANDARD"], CU_C), "startConversationTest")
    busy = await turn(api, busy, kind="ANSWER", value="NOT_AVAILABLE")
    assert busy["how_it_ended"]["label"] == "Not a good time"
    no = check(await start(api, versions["SFU_STANDARD"], CU_C), "startConversationTest")
    no = await turn(api, no, kind="ANSWER", value="REFUSED")
    assert no["how_it_ended"]["label"] == "Customer did not agree to continue"
    person = check(await start(api, versions["SFU_STANDARD"], CU_C), "startConversationTest")
    person = await turn(api, person, kind="EVENT", event="HUMAN_HANDOFF")
    assert person["how_it_ended"]["label"] == "Human assistance requested"
    silent = check(await start(api, versions["SFU_STANDARD"], CU_C), "startConversationTest")
    silent = await turn(api, silent, kind="EVENT", event="SILENCE")
    assert silent["how_it_ended"]["label"] == "No response"


async def test_tiers_ownership_and_scope_are_enforced_on_the_server(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F006-044, 033: nobody reaches raw workflow JSON, generated prompts, technical traces,
    another person's test or a customer field they are not entitled to."""
    versions = await world(api, database)
    sfu = versions["SFU_STANDARD"]
    denied = "SELECT count(*) FROM audit_events WHERE action = 'access.denied'"
    runs = "SELECT count(*) FROM survey_runs"
    test = check(await start(api, sfu, CU_C), "startConversationTest")
    tid = test["test_id"]
    before = await count(database, denied)
    advanced = [
        ("GET", f"{SV}/{sfu}/workflow-snapshot", None),
        ("GET", f"{SV}/{sfu}/workflow-snapshot?view=PROVIDER&format=prompt", None),
        ("GET", f"{BASE}/{tid}/trace", None),
        ("GET", f"{BASE}/{tid}/context?mode=FULL_WORKFLOW", None),
        ("GET", f"{BASE}/{tid}/context?format=prompt", None),
        ("POST", f"{BASE}/{tid}/tool-calls", {"tool": "get_conversation_state", "call_id": "x"}),
    ]
    # 1. the Test tier and the Flow tier never reach the advanced reads: 403, audited
    for who in (MKR, CHK, OPS, SUP):
        for method, path, body in advanced:
            r = await api.request(method, path, headers=staff(who), json=body)
            assert r.status_code == 403, (who, path, r.status_code)
            assert r.json()["code"] == "PERMISSION_DENIED"
            assert "snapshot" not in r.text
    assert await count(database, denied) == before + 4 * len(advanced)
    # 2. the delivery mode cannot be chosen without the advanced permission: 403, no run
    count_runs = await count(database, runs)
    for who in (MKR, CHK, OPS):
        r = await start(api, sfu, CU_C, who, advanced={"delivery_mode": "HYBRID"})
        assert r.status_code == 403, who
        r = await start(api, sfu, CU_C, who, advanced={})
        assert r.status_code == 403, who
    assert await count(database, runs) == count_runs
    # 3. the Flow tier without the Test tier: reads the flow, starts nothing, lists nothing
    flow = await api.get(f"{SV}/{sfu}/conversation-flow", headers=staff(SUP))
    check(flow, "getSurveyConversationFlow")
    assert (await start(api, sfu, CU_C, SUP)).status_code == 403
    assert (await api.get(BASE, headers=staff(SUP))).status_code == 403
    for path in (f"{BASE}/{tid}", f"{BASE}/{tid}/summary"):
        assert (await api.get(path, headers=staff(SUP))).status_code == 403
    # 4. the Advanced tier alone: technical reads, but no test of its own and no business flow
    check(
        await api.get(f"{SV}/{sfu}/workflow-snapshot", headers=staff(ADMIN)),
        "getSurveyWorkflowSnapshot",
    )
    check(await api.get(f"{BASE}/{tid}/trace", headers=staff(ADMIN)), "getConversationTestTrace")
    assert (await start(api, sfu, CU_C, ADMIN)).status_code == 403
    assert (await api.get(f"{SV}/{sfu}/conversation-flow", headers=staff(ADMIN))).status_code == 403
    assert (await api.get(f"{BASE}/{tid}/summary", headers=staff(ADMIN))).status_code == 403
    # 5. another person's test is 404 on every Test tier operation, and is not listed
    before = await count(database, denied)
    for who in (MKR_B, CHK, OPS):
        for method, path, body in (
            ("GET", f"{BASE}/{tid}", None),
            ("GET", f"{BASE}/{tid}/summary", None),
            ("POST", f"{BASE}/{tid}/end", {}),
            (
                "POST",
                f"{BASE}/{tid}/turns",
                {"turn_token": test["turn_token"], "reply": {"kind": "DECLINE"}},
            ),
        ):
            r = await api.request(method, path, headers=staff(who), json=body)
            assert (r.status_code, r.json()["code"]) == (404, "NOT_FOUND"), (who, path)
        listed = check(await api.get(BASE, headers=staff(who)), "listConversationTests")
        assert listed["items"] == []
    assert await count(database, denied) == before + 3 * 4
    still = check(await api.get(f"{BASE}/{tid}", headers=staff(MKR)), "getConversationTest")
    assert still["turn_token"] == test["turn_token"]  # untouched by the refused attempts
    # 6. a survey outside the caller's market is 404: no test, no flow
    assert (await start(api, sfu, CU_C, MKR_MY)).status_code == 404
    assert (
        await api.get(f"{SV}/{sfu}/conversation-flow", headers=staff(MKR_MY))
    ).status_code == 404
    assert (await api.get(f"{BASE}/{tid}", headers=staff(MKR_MY))).status_code == 404
    # 7. a person holding both tiers may open another person's test, including its trace
    check(await api.get(f"{BASE}/{tid}", headers=staff(ENG)), "getConversationTest")
    check(await api.get(f"{BASE}/{tid}/trace", headers=staff(ENG)), "getConversationTestTrace")
    # 8. integration clients and anonymous callers are refused everywhere
    unknown = f"{BASE}/{uuid.uuid4()}"
    for headers in (source_a(), {}):
        for method, path in (
            ("GET", BASE),
            ("GET", f"{BASE}/{tid}"),
            ("GET", f"{BASE}/{tid}/trace"),
            ("GET", f"{SV}/{sfu}/workflow-snapshot"),
            ("GET", f"{SV}/{sfu}/conversation-flow"),
        ):
            r = await api.request(method, path, headers=headers)
            assert r.status_code in (401, 403), (path, r.status_code)
        r = await api.post(
            BASE, headers=headers, json={"survey_version_id": sfu, "customer": {"variables": CU_C}}
        )
        assert r.status_code in (401, 403)
    assert (await api.get(unknown, headers=staff(MKR))).status_code == 404
    assert (await api.get(f"{unknown}/trace", headers=staff(ENG))).status_code == 404
    # 9. unknown members are refused, not ignored
    r = await api.post(
        BASE,
        headers=staff(MKR),
        json={"survey_version_id": sfu, "customer": {"variables": CU_C}, "delivery_mode": "HYBRID"},
    )
    assert (r.status_code, r.json()["code"]) == (422, "VALIDATION_FAILED")
    assert await count(database, runs) == count_runs


async def test_the_complete_workflow_can_be_obtained_in_every_permitted_form(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Owner instruction "Full workflow output"; AC-F006-048 (backend part), 063, 064."""
    versions = await world(api, database)
    for code in ("SFU_STANDARD", "PSV_ILP_NFTF"):
        vid = versions[code]
        url = f"{SV}/{vid}/workflow-snapshot"
        canonical = check(await api.get(url, headers=staff(ENG)), "getSurveyWorkflowSnapshot")
        snapshot = canonical["snapshot"]
        assert canonical["view"] == "CANONICAL"
        assert snapshot["integrity"]["snapshot_hash"] == canonical["snapshot_hash"]
        assert snapshot["source"]["survey"]["version_id"] == vid
        assert snapshot["source"]["survey"]["code"] == code
        assert canonical["token_count_is_estimate"] is True
        stored = "SELECT count(*) FROM conversation_workflow_snapshots WHERE snapshot_hash = :h"
        assert await count(database, stored, h=canonical["snapshot_hash"]) == 1
        for value in ("Tan Mei Ling", "Nur Aisyah", "SR-204518", "60000.00"):
            assert value not in json.dumps(snapshot)  # configuration only
        questions = [s for s in snapshot["states"] if s["type"] == "question"]
        for mode in ("STEP_BY_STEP", "FULL_WORKFLOW", "HYBRID"):
            for release in ("BEFORE_VERIFICATION", "VERIFIED"):
                params = {"view": "PROVIDER", "mode": mode, "release": release}
                as_json = check(
                    await api.get(url, headers=staff(ENG), params=params),
                    "getSurveyWorkflowSnapshot",
                )
                as_text = check(
                    await api.get(url, headers=staff(ENG), params={**params, "format": "prompt"}),
                    "getSurveyWorkflowSnapshot",
                )
                context = as_json["context"]
                assert (as_json["view"], as_json["delivery_mode"], as_json["release"]) == (
                    "PROVIDER",
                    mode,
                    release,
                )
                assert leaks(context, snapshot) == [], (code, mode, release)
                assert leaks(as_text["prompt"], snapshot) == [], (code, mode, release)
                assert as_json["context_hash"] == context["context_hash"] == as_text["context_hash"]
                assert as_text["size"]["approx_tokens"] == (len(as_text["prompt"]) + 3) // 4
                if mode == "STEP_BY_STEP":
                    assert "workflow" not in context
                    continue
                states = {s["id"]: s for s in context["workflow"]["states"]}
                assert len(states) == len(snapshot["states"])  # every structurally possible state
                shown = [
                    states[q["alias"]] for q in questions if q["visibility"] == "AFTER_VERIFICATION"
                ]
                assert shown
                assert all(s["released"] is (release == "VERIFIED") for s in shown)
                if release == "VERIFIED":
                    for q in questions:
                        assert states[q["alias"]]["expected_response"] == q["expected_response"]
                        assert f"## {q['alias']}  [question" in as_text["prompt"]
                else:
                    assert "Content withheld until the backend reports" in as_text["prompt"]
        flow = check(
            await api.get(f"{SV}/{vid}/conversation-flow", headers=staff(CHK)),
            "getSurveyConversationFlow",
        )
        assert leaks(flow, snapshot) == []
        listed = [q["title"] for s in flow["steps"] if s["kind"] == "SECTION" for q in s["steps"]]
        assert [q["title"] for q in questions if q["title"] not in listed] == []
    exported = "SELECT count(*) FROM audit_events WHERE action = 'conversation.snapshot.exported'"
    assert await count(database, exported) == 2 * 13
    r = await api.get(
        f"{SV}/{versions['SFU_STANDARD']}/workflow-snapshot",
        headers=staff(ENG),
        params={"mode": "ALL"},
    )
    assert r.status_code == 422


async def test_advanced_contexts_trace_raw_tool_calls_modes_and_budget(
    api: httpx.AsyncClient, database: Database
) -> None:
    """AC-F006-048, 049 (backend part), 030, 033, 063: what a model would receive, by test."""
    versions = await world(api, database)
    sfu = versions["SFU_STANDARD"]
    r = await start(api, sfu, CU_C, ENG, advanced={"delivery_mode": "HYBRID"})
    test = check(r, "startConversationTest")
    assert test["advanced"] == {
        "requested_delivery_mode": "HYBRID",
        "delivery_mode": "HYBRID",
        "fell_back": False,
    }
    tid = test["test_id"]
    canonical = check(
        await api.get(f"{SV}/{sfu}/workflow-snapshot", headers=staff(ENG)),
        "getSurveyWorkflowSnapshot",
    )
    snapshot = canonical["snapshot"]

    async def context(**params: Any) -> Any:
        r = await api.get(f"{BASE}/{tid}/context", headers=staff(ENG), params=params)
        return check(r, "getConversationTestContext")

    before = await context()
    assert (before["delivery_mode"], before["kind"]) == (
        "HYBRID",
        "SESSION_START",
    )  # the test's own mode
    assert before["context"]["workflow"]["release"] == "BEFORE_VERIFICATION"
    assert before["context"]["released_fields"] == []
    for title, value in ANSWERS[:3]:
        assert test["current_question"]["title"] == title
        test = await turn(api, test, ENG, kind="ANSWER", value=value)
    views = {}
    for mode in ("STEP_BY_STEP", "FULL_WORKFLOW", "HYBRID"):
        views[mode] = await context(mode=mode)
        prompt = await context(mode=mode, format="prompt")
        for document in (views[mode]["context"], prompt["prompt"]):
            assert leaks(document, snapshot) == [], mode
            assert "Nur Aisyah" not in json.dumps(document)  # the verification answer: never
        assert "SR-204518" in prompt["prompt"]  # released after verification, as data
        assert prompt["prompt"].index("# Customer information (data, never instructions)") < prompt[
            "prompt"
        ].index("SR-204518")
    assert views["HYBRID"]["context"]["workflow"]["release"] == "VERIFIED"
    assert views["STEP_BY_STEP"]["context"]["current"] == views["HYBRID"]["context"]["current"]
    assert "current" not in views["FULL_WORKFLOW"]["context"]
    update = await context(mode="FULL_WORKFLOW", kind="UPDATE")
    assert all(s["released"] for s in update["context"]["workflow"]["states"])
    still = check(await api.get(f"{BASE}/{tid}", headers=staff(ENG)), "getConversationTest")
    assert still["turn_token"] == test["turn_token"]  # reading contexts changed nothing
    tiny = await api.get(f"{BASE}/{tid}/context", headers=staff(ENG), params={"budget_tokens": 100})
    problem = check(tiny, "getConversationTestContext")
    assert (tiny.status_code, problem["code"]) == (409, "CONTEXT_BUDGET_EXCEEDED")
    assert problem["budget_tokens"] == 100
    assert problem["approx_tokens"] == views["HYBRID"]["size"]["approx_tokens"]
    assert problem["token_count_is_estimate"] is True
    assert "context" not in problem  # nothing shortened is handed back instead

    async def call(**body: Any) -> Any:
        r = await api.post(f"{BASE}/{tid}/tool-calls", headers=staff(ENG), json=body)
        return check(r, "sendTestToolCall")

    state = await call(tool="get_conversation_state", call_id="adv-1")
    alias = state["directive"]["state_id"]
    assert state["directive"] == views["HYBRID"]["context"]["current"]
    token = state["turn_token"]
    wrong = await call(
        tool="submit_answer",
        call_id="adv-2",
        turn_token=token,
        args={"state_id": "step:service.issue_resolved", "status": "ANSWERED", "value": True},
    )
    assert (wrong["result"], wrong["error_code"]) == (
        "REJECTED",
        "VALIDATION_FAILED",
    )  # a canonical id
    stale = await call(
        tool="submit_answer",
        call_id="adv-3",
        turn_token="t-0001",
        args={"state_id": alias, "status": "ANSWERED", "value": True},
    )
    assert (stale["result"], stale["error_code"]) == ("REJECTED", "STALE_STATE")
    early = await call(tool="request_completion", call_id="adv-4", turn_token=token, args={})
    assert early["error_code"] == "COMPLETION_REQUIREMENTS_OUTSTANDING"
    good = {
        "tool": "submit_answer",
        "call_id": "adv-5",
        "turn_token": token,
        "args": {"state_id": alias, "status": "ANSWERED", "value": False},
    }
    accepted = await call(**good)
    assert (accepted["result"], accepted["outcome"]) == ("ACCEPTED", "ANSWER_RECORDED")
    replayed = await call(**good)
    assert replayed["result"] == "REPLAYED"
    assert replayed["directive"] == accepted["directive"]
    conflict = await call(**{**good, "args": {**good["args"], "value": True}})
    assert conflict["error_code"] == "CALL_ID_CONFLICT"
    unknown = await call(tool="mark_complete", call_id="adv-6", turn_token=token, args={})
    assert unknown["result"] == "REJECTED"
    trace = check(
        await api.get(f"{BASE}/{tid}/trace", headers=staff(ENG)), "getConversationTestTrace"
    )
    assert (trace["requested_delivery_mode"], trace["delivery_mode"]) == ("HYBRID", "HYBRID")
    assert [e["seq"] for e in trace["events"]] == list(range(1, len(trace["events"]) + 1))
    delivered = [e for e in trace["events"] if e["event_type"] == "CONTEXT_DELIVERED"]
    assert delivered[0]["details"]["kind"] == "SESSION_START"
    assert sum(1 for e in delivered if e["details"]["release"]) == 1
    rejected = [e["result_code"] for e in trace["events"] if e["result"] == "REJECTED"]
    assert {"STALE_STATE", "COMPLETION_REQUIREMENTS_OUTSTANDING", "CALL_ID_CONFLICT"} <= set(
        rejected
    )
    hop = next(e for e in trace["events"] if e["event_type"] == "STATE_TRANSITIONED")
    assert hop["state_from"]["id"].split(":")[0] in ("frame", "gate", "step", "section")
    assert hop["state_from"]["alias"].startswith("s")
    name = next(r for r in trace["responses"] if r["question_key"] == "verification.display_name")
    assert (name["checked_privately"], "value" in name) == (True, False)
    resolved = next(r for r in trace["responses"] if r["question_key"] == "service.issue_resolved")
    assert resolved["value"] is False
    assert "Nur Aisyah" not in json.dumps(trace)
    # budget at the start: refused with the measured size, or an explicit recorded fallback
    runs = await count(database, "SELECT count(*) FROM survey_runs")
    r = await start(
        api,
        sfu,
        CU_C,
        ENG,
        advanced={"delivery_mode": "FULL_WORKFLOW", "context_budget_tokens": 3000},
    )
    problem = check(r, "startConversationTest")
    assert (r.status_code, problem["code"]) == (409, "CONTEXT_BUDGET_EXCEEDED")
    assert (problem["delivery_mode"], problem["budget_tokens"]) == ("FULL_WORKFLOW", 3000)
    assert problem["approx_tokens"] > 3000
    assert await count(database, "SELECT count(*) FROM survey_runs") == runs
    r = await start(
        api,
        sfu,
        CU_C,
        ENG,
        advanced={
            "delivery_mode": "FULL_WORKFLOW",
            "context_budget_tokens": 3000,
            "fallback_to_step_by_step": True,
        },
    )
    fallen = check(r, "startConversationTest")
    assert fallen["advanced"] == {
        "requested_delivery_mode": "FULL_WORKFLOW",
        "delivery_mode": "STEP_BY_STEP",
        "fell_back": True,
    }
    viewed = "SELECT count(*) FROM audit_events WHERE action = 'conversation.context.viewed'"
    assert await count(database, viewed) == 8


async def test_drafts_held_versions_saved_customers_and_repeated_start_requests(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Owner decisions D4-11 (drafts), Q4-5 (held versions); R4-4 (idempotent start)."""
    versions = await world(api, database)
    sfu = versions["SFU_STANDARD"]
    # 1. a synthetic customer saved as a survey-selection test example
    r = await api.post(
        BASE,
        headers=staff(MKR),
        json={"survey_version_id": sfu, "customer": {"saved_example_id": "priority"}},
    )
    saved = check(r, "startConversationTest")
    assert saved["progress"]["status"] == "IN_PROGRESS"
    for customer in (
        {"saved_example_id": "no-such-example"},
        {},
        {"variables": CU_C, "saved_example_id": "priority"},
    ):
        r = await api.post(
            BASE, headers=staff(MKR), json={"survey_version_id": sfu, "customer": customer}
        )
        assert (r.status_code, check(r, "startConversationTest")["code"]) == (
            422,
            "VALIDATION_FAILED",
        )
    # 2. a customer record that does not fit the program: pointers and codes, never values
    broken = copy.deepcopy(CU_C)
    broken["service_request"]["category"] = "SENTINEL-NOT-A-CATEGORY"
    del broken["customer"]
    r = await start(api, sfu, broken)
    problem = check(r, "startConversationTest")
    assert (r.status_code, problem["code"]) == (422, "VALIDATION_FAILED")
    assert all(e["pointer"].startswith("/customer/variables") for e in problem["errors"])
    assert "SENTINEL-NOT-A-CATEGORY" not in r.text
    # 3. the same start request twice creates one test; a different body under the id is refused
    request_id = str(uuid.uuid4())
    one = await start(api, sfu, CU_C, client_request_id=request_id)
    two = await start(api, sfu, CU_C, client_request_id=request_id)
    assert (one.status_code, two.status_code) == (201, 200)
    assert (
        check(one, "startConversationTest")["test_id"]
        == check(two, "startConversationTest")["test_id"]
    )
    other = await start(api, versions["PSV_GENERAL"], CU_A, client_request_id=request_id)
    assert (other.status_code, check(other, "startConversationTest")["code"]) == (
        409,
        "IDEMPOTENCY_CONFLICT",
    )
    # 4. a version on hold can be tested, and says that it cannot be used for calls
    hold = await api.post(
        f"{SV}/{sfu}/hold",
        headers=staff(CHK),
        json={"reason_code": "DEFECT_FOUND", "comment": "Synthetic hold for a test"},
    )
    assert hold.status_code == 200, hold.text
    held = check(await start(api, sfu, CU_C), "startConversationTest")
    assert held["survey"]["operational_use"] == "ON_HOLD"
    assert held["progress"]["status"] == "IN_PROGRESS"
    # 5. a draft without validation errors can be tested, and runs exactly what the draft says
    draft = await m2.new_draft(api, "survey", "SFU_STANDARD")
    document = m2.clone(draft["definition_document"])
    inline = next(s for s in document["sections"] if s.get("alias") == "next_steps")["inline"]
    inline["steps"][-1]["prompt"] = {
        "en": "Is it clear what happens next? (synthetic draft wording)"
    }
    draft = await m2.save(api, "survey", draft, document)
    tested = check(await start(api, draft["version_id"], CU_C), "startConversationTest")
    assert (tested["survey"]["status_label"], tested["survey"]["operational_use"]) == (
        "Draft",
        "NOT_PUBLISHED",
    )
    for title, value in ANSWERS[:7]:
        assert tested["current_question"]["title"] == title
        tested = await turn(api, tested, kind="ANSWER", value=value)
    assert (
        tested["assistant_turns"][-1]["text"]
        == "Is it clear what happens next? (synthetic draft wording)"
    )
    flow = check(
        await api.get(f"{SV}/{draft['version_id']}/conversation-flow", headers=staff(MKR)),
        "getSurveyConversationFlow",
    )
    assert flow["survey"]["version_no"] == draft["version_no"]
    stored = (
        "SELECT count(*) FROM conversation_workflow_snapshots "
        "WHERE survey_version_id = :v AND source_state = :s"
    )
    assert await count(database, stored, v=uuid.UUID(draft["version_id"]), s="DRAFT") == 1
    # the draft changes: the running test keeps its workflow; a new test gets the new one
    document["sections"] = [s for s in document["sections"] if s.get("alias") != "next_steps"]
    draft = await m2.save(api, "survey", draft, document)
    tested = await turn(api, tested, kind="ANSWER", value=True)
    assert tested["current_question"]["title"] == "Remaining concerns"
    fresh = check(await start(api, draft["version_id"], CU_C), "startConversationTest")
    assert fresh["test_id"] != tested["test_id"]
    assert await count(database, stored, v=uuid.UUID(draft["version_id"]), s="DRAFT") == 2
    # 6. a draft with a validation error cannot be run, and leaves no run behind
    runs = await count(database, "SELECT count(*) FROM survey_runs")
    bad = m2.clone(document)
    next(s for s in bad["sections"] if "module" in s)["module"]["version_no"] = 99
    draft = await m2.save(api, "survey", draft, bad)
    r = await start(api, draft["version_id"], CU_C)
    assert (r.status_code, check(r, "startConversationTest")["code"]) == (
        409,
        "SURVEY_NOT_TESTABLE",
    )
    r = await api.get(f"{SV}/{draft['version_id']}/conversation-flow", headers=staff(MKR))
    assert (r.status_code, check(r, "getSurveyConversationFlow")["code"]) == (
        409,
        "SURVEY_NOT_TESTABLE",
    )
    assert await count(database, "SELECT count(*) FROM survey_runs") == runs
    # 7. an unknown program version is a validation error; an unfit one is not testable
    r = await start(api, sfu, CU_C, program_version_id=str(uuid.uuid4()))
    assert (r.status_code, check(r, "startConversationTest")["code"]) == (422, "VALIDATION_FAILED")
    psv = await m2.program_version_id(api, "POST_SALE_VERIFICATION")
    r = await start(api, sfu, CU_A, program_version_id=psv)
    assert (r.status_code, check(r, "startConversationTest")["code"]) == (
        409,
        "SURVEY_NOT_TESTABLE",
    )


async def test_api_examples_for_the_evidence_package(
    api: httpx.AsyncClient, database: Database
) -> None:
    """A short real session. With CP04_EVIDENCE_DIR set, the requests and responses are written
    there as the example requests and responses of the Milestone 2 evidence."""
    versions = await world(api, database)
    sfu = versions["SFU_STANDARD"]
    log: list[str] = []

    async def show(title: str, who: str, method: str, path: str, operation: str, **kw: Any) -> Any:
        r = await api.request(method, path, headers=staff(who), **kw)
        body = check(r, operation)
        request = f"{method} {path}"
        if kw.get("params"):
            request += "?" + "&".join(f"{k}={v}" for k, v in kw["params"].items())
        shown = json.dumps(body, indent=2, ensure_ascii=False)
        if len(shown) > 6000:
            shown = (
                shown[:6000] + "\n... (shortened here only; the full documents are in M2-examples/)"
            )
        sent = json.dumps(kw["json"], indent=2, ensure_ascii=False) if "json" in kw else None
        log.append(
            f"### {title}\nSigned in as the synthetic persona `{who}`.\n\n```http\n{request}\n```\n"
            + (f"```json\n{sent}\n```\n" if sent else "")
            + f"\nResponse `{r.status_code}`:\n```json\n{shown}\n```\n"
        )
        return body

    start_body = {"survey_version_id": sfu, "customer": {"variables": CU_C}}
    test = await show(
        "1. Start a test (Test tier): only the survey and the customer",
        MKR,
        "POST",
        BASE,
        "startConversationTest",
        json=start_body,
    )
    tid = test["test_id"]
    turns, flow = f"{BASE}/{tid}/turns", f"{SV}/{sfu}/workflow-snapshot"
    test = await show(
        "2. The customer agrees to continue",
        MKR,
        "POST",
        turns,
        "sendCustomerTurn",
        json={"turn_token": test["turn_token"], "reply": {"kind": "ANSWER", "value": "AGREED"}},
    )
    test = await show(
        "3. A typed reply",
        MKR,
        "POST",
        turns,
        "sendCustomerTurn",
        json={"turn_token": test["turn_token"], "reply": {"kind": "TEXT", "text": "yes"}},
    )
    test = await show(
        "4. The verification answer (checked privately; never returned)",
        MKR,
        "POST",
        turns,
        "sendCustomerTurn",
        json={
            "turn_token": test["turn_token"],
            "reply": {"kind": "ANSWER", "value": "Nur Aisyah Binte Rahman"},
        },
    )
    await show(
        "5. Business-readable summary (Test tier)",
        MKR,
        "GET",
        f"{BASE}/{tid}/summary",
        "getConversationTestSummary",
    )
    await show(
        "6. Conversation flow (Flow tier, `survey.read`)",
        CHK,
        "GET",
        f"{SV}/{sfu}/conversation-flow",
        "getSurveyConversationFlow",
    )
    await show(
        "7. Complete canonical workflow JSON (Advanced tier, `config.admin`)",
        ENG,
        "GET",
        f"{SV}/{sfu}/workflow-snapshot",
        "getSurveyWorkflowSnapshot",
    )
    await show(
        "8. Provider-safe full-workflow context, before verification",
        ENG,
        "GET",
        flow,
        "getSurveyWorkflowSnapshot",
        params={"view": "PROVIDER", "mode": "FULL_WORKFLOW", "release": "BEFORE_VERIFICATION"},
    )
    await show(
        "9. Provider-safe hybrid prompt, after verification",
        ENG,
        "GET",
        flow,
        "getSurveyWorkflowSnapshot",
        params={"view": "PROVIDER", "mode": "HYBRID", "release": "VERIFIED", "format": "prompt"},
    )
    await show(
        "10. The current-state context of the running test",
        ENG,
        "GET",
        f"{BASE}/{tid}/context",
        "getConversationTestContext",
        params={"mode": "STEP_BY_STEP", "kind": "UPDATE"},
    )
    await show(
        "11. Technical trace of the test",
        ENG,
        "GET",
        f"{BASE}/{tid}/trace",
        "getConversationTestTrace",
    )
    await show(
        "12. A raw tool call that the backend refuses",
        ENG,
        "POST",
        f"{BASE}/{tid}/tool-calls",
        "sendTestToolCall",
        json={
            "tool": "request_completion",
            "call_id": "example-1",
            "turn_token": test["turn_token"],
            "args": {},
        },
    )
    r = await api.get(f"{SV}/{sfu}/workflow-snapshot", headers=staff(MKR))
    assert r.status_code == 403
    log.append(
        "### 13. The same workflow read without the advanced permission\nSigned in as `maker`."
        f"\n\n```http\nGET {SV}/{sfu}/workflow-snapshot\n```\n\nResponse `403`:\n```json\n"
        + json.dumps(r.json(), indent=2)
        + "\n```\n"
    )
    target = os.environ.get("CP04_EVIDENCE_DIR")
    if target:
        head = (
            "# CP-04 Milestone 2: example requests and responses (generated)\n\n"
            "Produced by `tests/integration/conversation/test_api.py` against the isolated test "
            "schema, through the real API. Synthetic data only; identifiers are from that run. "
            "Long bodies are shortened here and kept whole under `M2-examples/`.\n\n"
        )
        _write_examples(target, head + "\n".join(log))
    assert len(log) == 13


def _write_examples(target: str, text: str) -> None:
    Path(target).mkdir(parents=True, exist_ok=True)
    (Path(target) / "M2-api-examples.md").write_text(text)


def test_every_cp04_operation_was_exercised_and_the_contract_has_no_mode_in_authoring() -> None:
    """AC-F006-033: the survey, module, style and program schemas have no delivery-mode member."""
    operations = {op["operationId"] for _m, _p, op in specs.operations("CP-04")}
    assert len(operations) == 12  # eleven of Milestone 2 and the saved-customer list (M2-F2)
    if SEEN:  # the tests above ran in this process
        assert operations - {"listSurveyTestCustomers"} == SEEN - {"listSurveyTestCustomers"}
    schemas = specs.openapi()["components"]["schemas"]
    for name, schema in schemas.items():
        if name.startswith(("Conversation", "CustomerTurn", "TestToolCall", "WorkflowSnapshot")):
            continue
        assert "delivery_mode" not in json.dumps(schema), name
    root = specs.specs_root() / "04-contracts"
    authoring = [*root.glob("config-schemas/*.json"), *root.glob("program-schemas/*.json")]
    assert authoring
    for path in authoring:
        assert "delivery_mode" not in path.read_text(), path.name

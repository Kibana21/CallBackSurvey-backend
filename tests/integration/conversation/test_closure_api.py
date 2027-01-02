"""Covers AC-F006-061, 069, 070 and the Milestone 3 closure criteria AC-F006-075 to 080 through
the API (owner instruction of 2 Jan 2027):

- a reply whose response was lost after it was committed is safe to send again: it is recorded
  once, and the retry returns where the conversation is now; a reply from a stale tab is refused
  with the current conversation; replies that cannot be retried say so through the same answer;
- the summary, with its counts, the answers given before a changed one, and the four separate
  results (test ran, conversation completed, customer verified, no evaluation in a test);
- the path of a test by reference, agreeing with the conversation flow of the same version;
- a person's recent tests with the customer's name and how each ended, and only their own;
- saved customer values with how each may be presented, unchanged in substance;
- the synthetic Standards and Compliance persona: two existing roles, tests and the flow, no
  advanced area, no authoring;
- the exact S-14 survey is refused by the platform in each of the three delivery modes.

Synthetic data only. No model is called."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from tests.integration.conversation.test_api import (
    BASE,
    ENG,
    MKR,
    OPS,
    SV,
    check,
    count,
    start,
    turn,
    world,
)
from tests.support import m2, m3
from tests.support.cp02 import staff
from tests.support.cp04 import CU_B, CU_C

pytestmark = pytest.mark.db
SNC = "standards-compliance"
EVENTS = "SELECT count(*) FROM survey_run_events WHERE run_id = :r"
REVISIONS = "SELECT count(*) FROM response_revisions WHERE run_id = :r"
NAME = "Nur Aisyah Binte Rahman"


async def summary_of(api: httpx.AsyncClient, test: dict[str, Any], who: str = MKR) -> Any:
    return check(
        await api.get(f"{BASE}/{test['test_id']}/summary", headers=staff(who)),
        "getConversationTestSummary",
    )


async def test_a_reply_whose_response_was_lost_is_safe_to_send_again(
    api: httpx.AsyncClient, database: Database
) -> None:
    """The page cannot know whether a reply reached the service when the connection drops. It
    sends the SAME reply with the SAME turn token again. Whatever happened the first time, the
    answer is recorded once and the page is told where the conversation is now."""
    versions = await world(api, database)
    test = check(await start(api, versions["SFU_STANDARD"], CU_C), "startConversationTest")
    run = uuid.UUID(test["test_id"])
    test = await turn(api, test, kind="ANSWER", value="AGREED")
    test = await turn(api, test, kind="ANSWER", value=True)
    test = await turn(api, test, kind="ON_FILE", value=True)
    before = test
    # 1. The reply is committed; imagine its response never arrived.
    after = await turn(api, before, kind="ANSWER", value=False)
    events, revisions = (
        await count(database, EVENTS, r=run),
        await count(database, REVISIONS, r=run),
    )
    assert after["current_question"]["title"] == "Satisfaction score"
    # 2. The page sends it again, three times (a retry, and two impatient clicks).
    for _ in range(3):
        again = await turn(api, before, kind="ANSWER", value=False)
        assert again["last_reply"] == {
            "accepted": True,
            "label": "Already received",
            "repeated": True,
        }
        assert again["turn_token"] == after["turn_token"]
        assert again["current_question"] == after["current_question"]
        assert again["transcript"] == after["transcript"]
    assert await count(database, EVENTS, r=run) == events
    assert await count(database, REVISIONS, r=run) == revisions
    # 3. The request never reached the service at all: the first arrival is simply the reply.
    next_turn = await turn(api, after, kind="ANSWER", value=9)
    assert next_turn["last_reply"]["accepted"] is True
    assert next_turn["last_reply"].get("repeated") is not True
    # 4. Another tab still shows the old question and gives a DIFFERENT answer: refused, and
    #    the current conversation is returned, so the tab can show where things are.
    r = await api.post(
        f"{BASE}/{test['test_id']}/turns",
        headers=staff(MKR),
        json={"turn_token": before["turn_token"], "reply": {"kind": "ANSWER", "value": True}},
    )
    stale = check(r, "sendCustomerTurn")
    assert (r.status_code, stale["code"]) == (409, "STALE_TURN")
    assert stale["current"]["turn_token"] == next_turn["turn_token"]
    answers = {a["question"]: a["answer_label"] for a in stale["current"]["answered"]}
    assert answers["Issue resolved"] == "No"  # the first answer stands
    # 5. A page reload reads the same conversation; nothing is kept by the page.
    reloaded = check(
        await api.get(f"{BASE}/{test['test_id']}", headers=staff(MKR)), "getConversationTest"
    )
    assert reloaded["transcript"] == next_turn["transcript"]
    assert reloaded["turn_token"] == next_turn["turn_token"]
    # 6. Something the channel reports ("the call is cut off") ends the conversation once. Sent
    #    again after a lost response it cannot end it twice: the page is told it has ended.
    ended = await turn(api, next_turn, kind="EVENT", event="DISCONNECT")
    assert ended["progress"]["status"] == "ENDED"
    events = await count(database, EVENTS, r=run)
    r = await api.post(
        f"{BASE}/{test['test_id']}/turns",
        headers=staff(MKR),
        json={
            "turn_token": next_turn["turn_token"],
            "reply": {"kind": "EVENT", "event": "DISCONNECT"},
        },
    )
    body = check(r, "sendCustomerTurn")
    assert r.status_code == 409
    assert body["code"] in ("STALE_TURN", "TEST_ENDED")
    if body["code"] == "STALE_TURN":
        assert body["current"]["progress"]["status"] == "ENDED"
    assert await count(database, EVENTS, r=run) == events
    # 7. Ending a test twice changes nothing.
    for _ in range(2):
        r = await api.post(f"{BASE}/{test['test_id']}/end", headers=staff(MKR), json={})
        assert check(r, "endConversationTest")["progress"]["status"] == "ENDED"
    assert await count(database, EVENTS, r=run) == events


async def test_the_summary_counts_each_question_once_and_shows_a_changed_answer(
    api: httpx.AsyncClient, database: Database
) -> None:
    versions = await world(api, database)
    test = check(await start(api, versions["SFU_STANDARD"], CU_C), "startConversationTest")
    for value in ("AGREED", True):
        test = await turn(api, test, kind="ANSWER", value=value)
    test = await turn(api, test, kind="ON_FILE", value=True)
    for given in (True, 9):
        test = await turn(api, test, kind="ANSWER", value=given)
    # In progress: the flow of the same version and the path of the test agree by reference.
    flow = check(
        await api.get(f"{SV}/{versions['SFU_STANDARD']}/conversation-flow", headers=staff(MKR)),
        "getSurveyConversationFlow",
    )
    questions = {
        q["ref"]: q["title"]
        for s in flow["steps"]
        if s["kind"] == "SECTION"
        for q in s["steps"]
        if q["kind"] == "QUESTION"
    }
    path = test["flow_path"]
    assert questions[path["current_ref"]] == test["current_question"]["title"]
    assert [questions[r] for r in path["asked_refs"]] == path["asked"]
    assert [questions[r] for r in path["not_asked_refs"]] == ["What could be better"]
    assert {s["ref"] for s in path["sections"]} == {
        s["ref"] for s in flow["steps"] if s["kind"] == "SECTION"
    }
    summary = await summary_of(api, test)
    assert summary["ended"] is False
    assert summary["result"]["conversation_completed"] is False
    assert summary["counts"]["not_applicable"] == 1
    # The customer changes the score: the question that was not applicable is now asked.
    score = next(a for a in test["answered"] if a["question"] == "Satisfaction score")
    test = await turn(api, test, kind="CORRECTION", ref=score["ref"], value=3)
    test = await turn(api, test, kind="ANSWER", value="The refund took three weeks.")
    test = await turn(api, test, kind="ANSWER", value="YES_PHONE")
    test = await turn(api, test, kind="ANSWER", value=True)
    test = await turn(api, test, kind="DECLINE")
    assert test["how_it_ended"]["completed"] is True
    summary = await summary_of(api, test)
    counts = summary["counts"]
    assert summary["result"] == {
        "test_ran": True,
        "conversation_completed": True,
        "verification": "PASSED",
        "evaluation": "NOT_PERFORMED_IN_A_TEST",
    }
    assert counts["asked"] == counts["answered"] + counts["declined"] + counts["unclear"]
    assert (counts["declined"], counts["changed"], counts["not_applicable"]) == (1, 1, 0)
    assert counts["not_reached"] == 0
    assert counts["asked"] == counts["questions_in_survey"]
    changed = next(q for q in summary["questions_asked"] if q["question"] == "Satisfaction score")
    assert changed["answer_label"] == "3"
    assert changed["earlier_answer_labels"] == ["9"]
    # The verification answer is never listed as changed, as an earlier answer, or at all.
    private = next(q for q in summary["questions_asked"] if q["question"] == "Name on the request")
    assert private["answer_label"] == "Checked privately"
    assert "earlier_answer_labels" not in private
    assert NAME not in json.dumps(summary, ensure_ascii=False)
    assert [s["status"] for s in summary["sections"]] == ["DONE"] * len(summary["sections"])


async def test_recent_tests_name_the_customer_and_are_the_callers_own(
    api: httpx.AsyncClient, database: Database
) -> None:
    versions = await world(api, database)
    sfu = versions["SFU_STANDARD"]
    saved = check(
        await api.post(
            BASE,
            headers=staff(MKR),
            json={"survey_version_id": sfu, "customer": {"saved_example_id": "priority"}},
        ),
        "startConversationTest",
    )
    typed = check(await start(api, sfu, CU_C), "startConversationTest")
    typed = await turn(api, typed, kind="EVENT", event="OPT_OUT")
    theirs = check(await start(api, sfu, CU_C, who=OPS), "startConversationTest")
    page = check(await api.get(BASE, headers=staff(MKR)), "listConversationTests")
    mine = {i["test_id"]: i for i in page["items"]}
    assert theirs["test_id"] not in mine  # never another person's test or customer
    assert mine[saved["test_id"]]["customer"] == saved["customer"]
    assert mine[saved["test_id"]]["customer"]["label"] != "Entered for this test"
    assert (mine[saved["test_id"]]["ended"], mine[saved["test_id"]]["completed"]) == (False, None)
    assert mine[saved["test_id"]]["ended_at"] is None
    ended = mine[typed["test_id"]]
    assert ended["customer"] == {"label": "Entered for this test"}
    assert (ended["ended"], ended["completed"]) == (True, False)
    assert ended["ended_at"] is not None
    assert ended["how_it_ended_label"] == "Asked not to be called again"
    assert NAME not in json.dumps(page, ensure_ascii=False)  # a label, never a value
    other = check(await api.get(BASE, headers=staff(OPS)), "listConversationTests")
    assert [i["test_id"] for i in other["items"]] == [theirs["test_id"]]
    # A repeated test is a new test of its own: nothing is carried over but the customer.
    r = await api.post(
        BASE,
        headers=staff(MKR),
        json={"survey_version_id": sfu, "customer": {"same_as_test_id": typed["test_id"]}},
    )
    again = check(r, "startConversationTest")
    assert again["test_id"] != typed["test_id"]
    assert again["progress"]["status"] == "IN_PROGRESS"
    assert again["answered"] == []
    assert again["flow_path"]["asked_refs"] == []
    assert "how_it_ended" not in again
    fresh = await summary_of(api, again)
    assert fresh["verification"]["status"] == "NOT_EVALUATED"
    assert fresh["requests"] == []
    assert fresh["counts"]["asked"] == 0


async def test_saved_customer_values_say_how_they_may_be_presented(
    api: httpx.AsyncClient, database: Database
) -> None:
    versions = await world(api, database)
    kinds: dict[str, set[str]] = {}
    for code in ("SFU_STANDARD", "PSV_ILP_NFTF"):
        page = check(
            await api.get(f"{SV}/{versions[code]}/test-customers", headers=staff(MKR)),
            "listSurveyTestCustomers",
        )
        for item in page["items"]:
            for row in item["preview"]:
                kinds.setdefault(row["kind"], set()).add(row["value"])
    assert {"TEXT", "DATE", "YES_NO", "NUMBER"} <= set(kinds)
    # The stored value is unchanged: a date stays an ISO date, No stays No, never "false" or 0.
    assert all(len(v) == 10 and v[4] == "-" for v in kinds["DATE"])
    assert kinds["YES_NO"] <= {"Yes", "No"}
    for values in kinds.values():
        assert not values & {"None", "null", "undefined", "False", "True"}


async def test_the_standards_and_compliance_persona_tests_and_reads_the_flow_only(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Two existing roles, exactly as the synthetic seed gives them. No role, permission or
    grant was changed; no administrator role; maker-checker separation untouched."""
    from callbacksurvey.modules.access.synthetic_seed import SEED

    roles = {(role, markets) for _t, ref, role, markets in SEED if ref == f"synthetic:{SNC}"}
    assert roles == {("COMPLIANCE_REVIEWER", ("SG",)), ("SURVEY_CHECKER", ("SG",))}
    versions = await world(api, database)  # the world runs the synthetic seed itself
    sfu = versions["SFU_STANDARD"]
    page = check(
        await api.get(f"{SV}/{sfu}/test-customers", headers=staff(SNC)), "listSurveyTestCustomers"
    )
    body = {
        "survey_version_id": sfu,
        "customer": {"saved_example_id": page["items"][0]["saved_example_id"]},
    }
    test = check(await api.post(BASE, headers=staff(SNC), json=body), "startConversationTest")
    test = await turn(api, test, SNC, kind="ANSWER", value="AGREED")
    test = await turn(api, test, SNC, kind="ANSWER", value=True)
    test = await turn(api, test, SNC, kind="ON_FILE", value=True)
    assert test["current_question"]["title"] == "Issue resolved"
    assert (await summary_of(api, test, SNC))["verification"]["status"] == "PASSED"
    flow = await api.get(f"{SV}/{sfu}/conversation-flow", headers=staff(SNC))
    assert flow.status_code == 200
    # Not the advanced area, by any of its operations.
    for path in (
        f"{BASE}/{test['test_id']}/trace",
        f"{BASE}/{test['test_id']}/context",
        f"{SV}/{sfu}/workflow-snapshot",
    ):
        assert (await api.get(path, headers=staff(SNC))).status_code == 403, path
    r = await api.post(
        BASE,
        headers=staff(SNC),
        json={**body, "advanced": {"delivery_mode": "FULL_WORKFLOW"}},
    )
    assert r.status_code == 403
    call = {"tool": "end_conversation", "call_id": "x-1", "args": {}}
    r = await api.post(f"{BASE}/{test['test_id']}/tool-calls", headers=staff(SNC), json=call)
    assert r.status_code == 403
    # Not an author: a draft cannot be created by this person.
    survey = await m2.by_code(api, "survey", "SFU_STANDARD")
    r = await api.post(f"{m2.SURVEYS}/{survey['survey_id']}/versions", headers=staff(SNC), json={})
    assert r.status_code in (403, 404, 405)
    # Another person's test is not visible to it.
    theirs = check(await start(api, sfu, CU_C), "startConversationTest")
    r = await api.get(f"{BASE}/{theirs['test_id']}", headers=staff(SNC))
    assert r.status_code == 404


async def test_the_exact_s14_survey_is_refused_in_each_of_the_three_modes(
    api: httpx.AsyncClient, database: Database
) -> None:
    """Owner decision (Milestone 3 closure): the configuration-level protection is accepted.
    A mandatory section that compares an optional customer field without allowing for a missing
    value is refused before anything is stored, whatever the delivery mode. NORMAL SERVICE-LEVEL
    COVERAGE: no rule is set aside here. (The engine's own second line of defence is proved in
    test_modes.py by a test that deliberately sets the authoring rule aside, and by the
    authorable calculated-field variant.)"""
    from tests.unit.conversation.test_engine_golden import _term_check

    await world(api, database)
    section = next(x for x in _term_check().document["sections"] if x["alias"] == "long_term")
    draft = await m2.new_draft(api, "survey", "PSV_GENERAL")
    document = m2.clone(draft["definition_document"])
    document["sections"].insert(len(document["sections"]) - 1, section)
    draft = await m2.save(api, "survey", draft, document)
    runs = "SELECT count(*) FROM survey_runs"
    before = await count(database, runs)
    seen = set()
    for mode in ("STEP_BY_STEP", "FULL_WORKFLOW", "HYBRID"):
        r = await start(api, draft["version_id"], CU_B, who=ENG, advanced={"delivery_mode": mode})
        problem = r.json()
        seen.add((r.status_code, problem["code"]))
        assert problem["code"] == "SURVEY_NOT_TESTABLE", (mode, r.text[:300])
    assert len(seen) == 1  # the same refusal in every mode
    r = await start(api, draft["version_id"], CU_B)  # and with no mode given at all
    assert r.json()["code"] == "SURVEY_NOT_TESTABLE"
    assert await count(database, runs) == before
    async with database.session() as s:
        operational = int(await s.scalar(text("SELECT count(*) FROM callback_cases")) or 0)
    assert operational == 0
    assert m3 is not None


async def test_the_value_on_file_leaks_through_no_response_error_or_log(
    api: httpx.AsyncClient, database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC-F006-084, 069 (Q4-13). The simulated verification answers use the value on file on the
    server. It must appear in nothing a person or a program can read: the conversation, the
    summary, the list of tests, the technical responses and trace, every generated context and
    prompt in every mode (what Copy and "Save as file" would hold), the canonical workflow, an
    error of any kind, or the service's own log."""
    versions = await world(api, database)
    sfu = versions["SFU_STANDARD"]
    secret = m3.scenarios("SERVICE_FOLLOW_UP")["satisfaction-topic"]["variables"]["customer"][
        "display_name"
    ]
    assert len(secret) > 5
    body = {"survey_version_id": sfu, "customer": {"saved_example_id": "satisfaction-topic"}}
    seen: list[str] = []

    async def get(path: str, who: str = ENG) -> None:
        r = await api.get(path, headers=staff(who))
        assert r.status_code == 200, (path, r.status_code, r.text[:200])
        seen.append(r.text)

    capsys.readouterr()  # from here on, everything the service writes is examined
    r = await api.post(BASE, headers=staff(ENG), json=body)
    test = check(r, "startConversationTest")
    seen.append(r.text)
    root = f"{BASE}/{test['test_id']}"

    async def everything() -> None:
        await get(root)
        await get(f"{root}/summary")
        await get(BASE)
        await get(f"{root}/trace")
        for mode in ("STEP_BY_STEP", "FULL_WORKFLOW", "HYBRID"):
            for form in ("json", "prompt"):
                for kind in ("SESSION_START", "UPDATE"):
                    await get(f"{root}/context?mode={mode}&format={form}&kind={kind}")
                for release in ("BEFORE_VERIFICATION", "VERIFIED"):
                    await get(
                        f"{SV}/{sfu}/workflow-snapshot?view=PROVIDER&mode={mode}"
                        f"&format={form}&release={release}"
                    )
        await get(f"{SV}/{sfu}/workflow-snapshot?view=CANONICAL")
        await get(f"{SV}/{sfu}/conversation-flow")
        await get(f"{SV}/{sfu}/test-customers")

    for value in ("AGREED", True):
        r = await api.post(
            f"{root}/turns",
            headers=staff(ENG),
            json={"turn_token": test["turn_token"], "reply": {"kind": "ANSWER", "value": value}},
        )
        test = check(r, "sendCustomerTurn")
        seen.append(r.text)
    assert test["reply_options"]["checked_privately"] is True
    await everything()  # at the verification question, before any answer
    # Errors at the verification question: a stale reply, a malformed reply, a wrong tool call.
    for reply, token in (
        ({"kind": "ON_FILE", "value": True}, "t-0001"),
        ({"kind": "ON_FILE", "value": "yes"}, test["turn_token"]),
        ({"kind": "ON_FILE"}, test["turn_token"]),
        ({"kind": "CORRECTION", "ref": "s007", "value": "x"}, test["turn_token"]),
    ):
        r = await api.post(
            f"{root}/turns", headers=staff(ENG), json={"turn_token": token, "reply": reply}
        )
        seen.append(r.text)
    call = {"tool": "submit_answer", "call_id": "leak-1", "args": {"state_id": "s999"}}
    seen.append((await api.post(f"{root}/tool-calls", headers=staff(ENG), json=call)).text)
    # A wrong answer, then the right one: verified at the second try.
    for value in (False, True):
        r = await api.post(
            f"{root}/turns",
            headers=staff(ENG),
            json={"turn_token": test["turn_token"], "reply": {"kind": "ON_FILE", "value": value}},
        )
        test = check(r, "sendCustomerTurn")
        seen.append(r.text)
    assert test["current_question"]["title"] == "Issue resolved"
    await everything()  # after verification, when withheld content has been released
    # Another person asking for this test, and a person without the advanced permission.
    seen.append((await api.get(root, headers=staff(OPS))).text)
    seen.append((await api.get(f"{root}/trace", headers=staff(MKR))).text)
    log = capsys.readouterr()
    assert len(seen) > 60
    for text_seen in (*seen, log.out, log.err):
        assert secret not in text_seen
        assert secret.split()[0] not in text_seen  # nor a part of it
    # The shortcut exists only where a question is checked privately, and never decides.
    r = await api.post(
        f"{root}/turns",
        headers=staff(ENG),
        json={"turn_token": test["turn_token"], "reply": {"kind": "ON_FILE", "value": True}},
    )
    refused = check(r, "sendCustomerTurn")
    assert refused["last_reply"]["accepted"] is False
    assert refused["turn_token"] == test["turn_token"]

"""Covers AC-F006-001 (valid route), 004, 005, 010..015, 017..019, 058..060, 065, 066 and the
engine part of 038: golden conversations S-01..S-15 (cp04-conversation-scenarios.md) through the
real engine on the compiled snapshots of the synthetic fixtures. TC-F006-004, 010..015, 017..019,
058..060, 065, 066. No model, no database."""

from __future__ import annotations

import copy
from typing import Any

from callbacksurvey.modules.conversation.engine import REASONS
from tests.support import cp04
from tests.support.cp04 import CU_A, CU_B, CU_C, CU_D, DECLINE, UNCLEAR, Conv

PSV_A: dict[str, Any] = {
    "opening.good_time": True,
    "verification.full_name": "tan mei ling",  # compared privately, case-insensitively
    "purchase.purchase_confirmed": True,
    "purchase.payment_recall": "ANNUAL",
    "purchase.bought_for": "SELF",
    "understanding.features_explained": True,
    "investment_linked.value_can_fall": True,
    "investment_linked.charges_explained": "PARTLY",
    "replacement.replaced_existing": True,
    "replacement.downsides_explained": "VERBALLY",
    "replacement.documents_received": ["DECLARATION"],
    "replacement.switch_note": "No.",
    "nftf_channel.adviser_contact": "VIDEO",
    "nftf_channel.documents_before": True,
    "enhanced.decided_freely": True,
    "conclusion.anything_else": "No, that is all.",
}
PSV_B: dict[str, Any] = {
    "opening.good_time": True,
    "verification.full_name": "Lim Wei Jie",
    "purchase.purchase_confirmed": True,
    "purchase.payment_recall": "MONTHLY",
    "purchase.bought_for": "FAMILY",
    "understanding.features_explained": True,
    "understanding.risk_understanding": "UNDERSTOOD",
    "conclusion.anything_else": "Nothing.",
}
SFU_C: dict[str, Any] = {
    "opening.good_time": True,
    "verification.display_name": "Nur Aisyah Binte Rahman",
    "service.issue_resolved": False,
    "service.satisfaction_score": 4,
    "service.what_could_improve": "The refund took three weeks.",
    "service.contact_again": "YES_PHONE",
    "next_steps.next_steps_clear": True,
    "conclusion.anything_else": "No.",
}


def ending(c: Conv) -> tuple[str, str, str]:
    e = c.ended
    assert e is not None
    return e["run_status"], e["conversation_disposition"], e["end_reason"]


def delivered(c: Conv, purpose_state: str) -> int:
    return sum(
        1
        for e in c.events
        if e["type"] == "MESSAGE_DELIVERED" and e["details"]["state"] == purpose_state
    )


def test_s01_insurance_conversation_with_several_modules_is_one_conversation() -> None:
    c = Conv("PSV_ILP_NFTF", CU_A).run(PSV_A)
    assert ending(c) == ("COMPLETE", "COMPLETED", "COMPLETED")
    assert c.asked() == list(PSV_A)
    summary = c.summary()
    assert [q["question"] for q in summary["not_needed"]] == [
        "understanding.risk_understanding",
        "enhanced.pressure_note",
    ]
    undecided = summary["could_not_be_decided"]
    assert [(q["question"], q["cause"], q["mandatory"]) for q in undecided] == [
        ("understanding.understanding_note", "DEPENDS_ON_ANSWERS", False)
    ]
    assert summary["mandatory_outstanding"] == summary["mandatory_declined"] == []
    assert summary["verification"] == {
        "status": "PASSED",
        "attempts_used": 1,
        "attempts_allowed": 2,
    }
    # one opening, one disclosure, one verification stage, one closing (AC-F006-010)
    for state in ("frame:opening", "frame:disclosure", "frame:closing"):
        assert delivered(c, state) == 1
    assert sum(1 for t in c.said if t.startswith("Hello")) == 1
    assert (
        sum(
            1
            for e in c.events
            if e["type"] == "GATE_EVALUATED" and e["details"]["gate"] == "identity"
        )
        == 1
    )
    # the protected purchase date is spoken only after verification, formatted
    assert any("12 December 2026" in t for t in c.said)
    first_purchase = next(i for i, t in enumerate(c.said) if "12 December 2026" in t)
    assert any("full name" in t for t in c.said[:first_purchase])
    # a concern was noted by the authored flags: the closing for that case is used (a candidate)
    assert c.said[-1].startswith("Thank you. A colleague may follow up")
    assert c.values["flags"]["replacement.downsides_explained"] == "CONCERN"
    # simulation: evidence that cannot exist is recorded as not available, never satisfied
    assert summary["evidence"] == "NOT_AVAILABLE_IN_SIMULATION"
    assert c.state["evidence"] == {"verification.full_name": "NOT_AVAILABLE_IN_SIMULATION"}
    # verification answers are never in the summary: only the safe result
    name = next(q for q in summary["questions_asked"] if q["question"] == "verification.full_name")
    assert name["result"] == "MATCHED"
    assert "answer" not in name
    # no business outcome exists anywhere in a run
    text = str(c.state) + str(summary)
    assert not any(word in text for word in ("'PASS'", "ESCALATE", "'REVIEW'"))


def test_s02_non_insurance_service_follow_up() -> None:
    c = Conv("SFU_STANDARD", CU_C).run(SFU_C)
    assert ending(c) == ("COMPLETE", "COMPLETED", "COMPLETED")
    assert c.asked() == list(SFU_C)
    assert "Your request SR-204518 was closed on 18 December 2026." in c.said
    s = c.summary()
    assert s["not_needed"] == []
    assert s["could_not_be_decided"] == []
    assert s["evidence"] == "NOT_REQUIRED"


def test_s03_conditional_modules_give_two_conversations_from_one_survey() -> None:
    b = Conv("PSV_GENERAL", CU_B).run(PSV_B)
    assert ending(b)[0] == "COMPLETE"
    assert "replacement.replaced_existing" not in b.asked()
    assert "investment_linked.value_can_fall" not in b.asked()
    assert "understanding.risk_understanding" in b.asked()
    applied = b.state["applicability"]
    assert applied["section:replacement"] == {
        "result": "DOES_NOT_APPLY",
        "reason": "MODULE_NOT_APPLICABLE",
    }
    assert b.state["answer_status"]["replacement.downsides_explained"] == "NOT_APPLICABLE"
    a = Conv("PSV_GENERAL", CU_A).run(
        {k: v for k, v in PSV_A.items() if not k.startswith(("nftf", "enhanced"))}
    )
    assert ending(a)[0] == "COMPLETE"
    assert {"replacement.replaced_existing", "investment_linked.value_can_fall"} <= set(a.asked())
    assert "understanding.risk_understanding" not in a.asked()


def test_s04_verification_failure_ends_without_sharing_anything() -> None:
    c = Conv("PSV_GENERAL", CU_B).run({"opening.good_time": True})
    assert c.key == "verification.full_name"
    assert c.last.directive["question"]["verification_attempt"] == {"number": 1, "of": 2}
    assert c.last.directive["question"]["checked_privately"] is True
    out = c.answer("It's Lim")
    assert out.outcome == "VERIFICATION_RETRY"
    assert c.key == "verification.full_name"
    assert out.directive["question"]["verification_attempt"] == {"number": 2, "of": 2}
    assert c.unclear("OFF_TOPIC").outcome == "CLARIFY"
    assert c.said[-1] == "Sorry, I did not catch that. Could you say it again?"
    out = c.answer("William Lim")
    assert out.outcome == "ENDED"
    assert ending(c) == ("UNVERIFIABLE", "IDENTITY_UNVERIFIED", "IDENTITY_FAILED")
    assert c.state["gates"]["identity"] == "FAILED"
    assert c.engine.verification_status(c.state) == "FAILED"
    said = " ".join(c.said)
    assert "purchase" not in said.lower()
    assert "2026" not in said
    assert not any(e["type"] == "FIELDS_RELEASED" for e in c.events)
    assert c.summary()["mandatory_outstanding"] == [
        "step:purchase.purchase_confirmed",
        "step:understanding.features_explained",
    ]
    # the two attempts are two revisions of the same answer; neither is lost
    names = [r for r in c.revisions if r["question_key"] == "verification.full_name"]
    assert [(r["revision_no"], r["supersedes_revision_no"]) for r in names] == [(1, None), (2, 1)]
    # nothing in the run state or in what is returned holds the value on file
    assert "Lim Wei Jie" not in str(c.state) + str(c.last.directive) + str(c.summary())


def test_s05_callback_is_recorded_and_nothing_is_booked() -> None:
    c = Conv("SFU_STANDARD", CU_C).run({k: SFU_C[k] for k in list(SFU_C)[:2]})
    assert c.key == "service.issue_resolved"
    out = c.call("request_callback", preferred_time_text="tomorrow after six")
    assert out.outcome == "ENDED"
    assert c.said[-1] == "Of course."
    assert ending(c) == ("INCOMPLETE", "CALLBACK_REQUESTED", "CALLBACK_REQUESTED")
    assert c.state["follow_up"] == {"callback": "REQUESTED"}
    assert c.values["text"] == {"callback_preferred_time": "tomorrow after six"}
    assert "tomorrow" not in str(c.state)  # what the customer said is protected content
    assert c.summary()["mandatory_outstanding"] == ["step:service.issue_resolved"]


def test_s06_opt_out_ends_at_once_and_differs_from_a_refusal() -> None:
    c = Conv("PSV_GENERAL", CU_B)
    assert c.at == "gate:disclosure"
    out = c.call("record_opt_out")
    assert out.outcome == "ENDED"
    assert c.said[-1] == "I have noted that you do not wish to be called. Goodbye."
    assert ending(c) == ("INCOMPLETE", "REFUSED", "OPT_OUT")
    assert c.state["follow_up"] == {"opt_out": "REQUESTED"}
    assert c.answer(True).error_code == "RUN_ENDED"
    assert c.call("request_callback").error_code == "RUN_ENDED"
    refusal = Conv("PSV_GENERAL", CU_B)
    refusal.call("report_conversation_event", event="CUSTOMER_REFUSED")
    assert ending(refusal) == ("INCOMPLETE", "REFUSED", "CUSTOMER_REFUSED")
    assert refusal.state["follow_up"] == {}  # distinguishable: no recorded request


def test_s07_answer_specific_routing() -> None:
    a = Conv("SFU_STANDARD", CU_C).run({**SFU_C, "service.contact_again": "NO"})
    assert ending(a)[0] == "COMPLETE"
    assert "next_steps.next_steps_clear" not in a.asked()
    assert not any("SR-204518" in t for t in a.said)  # the statement was routed past
    assert a.state["applicability"]["step:next_steps.next_steps_clear"]["reason"] == "ROUTED_PAST"
    b = Conv("PSV_GENERAL", CU_A).run({**PSV_A, "replacement.replaced_existing": False})
    assert ending(b)[0] == "COMPLETE"  # the mandatory follow-up definitively does not apply
    assert (
        b.state["applicability"]["step:replacement.downsides_explained"]["result"]
        == "DOES_NOT_APPLY"
    )
    assert b.values["flags"]["replacement.replaced_existing"] == "CONCERN"
    c = Conv("SFU_STANDARD", CU_C).run({"opening.good_time": False})
    # Q4-6: "cannot talk now" at the opening is unavailability, never a refusal
    assert ending(c) == ("INCOMPLETE", "INCOMPLETE", "NOT_AVAILABLE")


def test_s08_correction_keeps_the_first_answer_and_asks_what_now_applies() -> None:
    replies = {**SFU_C, "service.issue_resolved": True, "service.satisfaction_score": 7}
    c = Conv("SFU_STANDARD", CU_C).run({k: replies[k] for k in list(replies)[:4]})
    assert c.key == "service.contact_again"  # "what could be better" did not apply (7)
    out = c.correct("service.satisfaction_score", 5)
    assert out.outcome == "ANSWER_REVISED"
    assert c.key == "service.what_could_improve"  # it applies now (5 is 6 or lower)
    scores = [r for r in c.revisions if r["question_key"] == "service.satisfaction_score"]
    assert [
        (r["revision_no"], r["answer"]["value"], r["revision_reason"], r["supersedes_revision_no"])
        for r in scores
    ] == [
        (1, 7, "INITIAL", None),
        (2, 5, "CUSTOMER_CORRECTION", 1),
    ]
    c.run(replies)
    assert ending(c)[0] == "COMPLETE"
    # a verification answer cannot be corrected; nor anything after the ending
    d = Conv("SFU_STANDARD", CU_C).run({k: SFU_C[k] for k in list(SFU_C)[:3]})
    assert (
        d.correct("verification.display_name", "Someone Else").error_code
        == "CORRECTION_NOT_PERMITTED"
    )
    assert c.correct("service.satisfaction_score", 9).error_code == "RUN_ENDED"


def test_s09_unclear_mandatory_answer_prevents_completion() -> None:
    c = Conv("SFU_STANDARD", CU_C).run({k: SFU_C[k] for k in list(SFU_C)[:2]})
    assert c.key == "service.issue_resolved"
    assert c.unclear("FILLER").outcome == "CLARIFY"  # filler is never an answer and costs nothing
    assert c.said[-1] == "Take your time."
    assert c.unclear("FILLER").outcome == "CLARIFY"
    assert c.state["clarifications"] == {}
    assert c.unclear().outcome == "CLARIFY"
    assert c.last.directive["question"]["clarifications_left"] == 0
    assert c.unclear().outcome == "CLARIFICATION_LIMIT_REACHED"
    assert c.state["answer_status"]["service.issue_resolved"] == "UNCLEAR"
    assert c.key == "service.satisfaction_score"  # the conversation moves on
    assert c.call("request_completion").error_code == "COMPLETION_REQUIREMENTS_OUTSTANDING"
    assert c.last.directive["outstanding_mandatory"] == [
        c.engine.alias["step:service.issue_resolved"]
    ]
    c.run(SFU_C)
    assert ending(c) == ("INCOMPLETE", "INCOMPLETE", "MANDATORY_OUTSTANDING")
    assert c.state["gates"]["completion"] == "FAILED"
    assert c.engine.verification_status(c.state) == "PASSED"
    assert delivered(c, "frame:closing") == 0  # the closing of a completed survey is not said


def test_s10_refusals_and_declines() -> None:
    a = Conv("SFU_STANDARD", CU_C).run({k: SFU_C[k] for k in list(SFU_C)[:3]})
    a.call("report_conversation_event", event="CUSTOMER_REFUSED")
    assert ending(a) == ("INCOMPLETE", "REFUSED", "CUSTOMER_REFUSED")
    b = Conv("PSV_GENERAL", CU_B).run({**PSV_B, "purchase.purchase_confirmed": DECLINE})
    assert ending(b) == ("UNVERIFIABLE", "INCOMPLETE", "ESSENTIAL_QUESTION_DECLINED")
    assert b.engine.verification_status(b.state) == "PASSED"  # still recorded as verified
    c = Conv("SFU_STANDARD", CU_C).run({**SFU_C, "service.issue_resolved": DECLINE})
    assert ending(c) == ("INCOMPLETE", "INCOMPLETE", "QUESTION_DECLINED_HANDOFF")
    assert c.state["follow_up"] == {"handoff": "QUESTION_DECLINED"}
    d = Conv("SFU_STANDARD", CU_C).run(
        {
            k: (
                v
                if k in ("opening.good_time", "verification.display_name", "service.issue_resolved")
                else DECLINE
            )
            for k, v in SFU_C.items()
        }
    )
    assert ending(d)[0] == "COMPLETE"  # declining optional questions is permitted
    assert d.state["answer_status"]["service.satisfaction_score"] == "DECLINED"
    assert d.summary()["mandatory_declined"] == []
    e = Conv("PSV_GENERAL", CU_B).run({**PSV_B, "understanding.features_explained": DECLINE})
    assert ending(e) == ("COMPLETE", "COMPLETED", "COMPLETED")  # the configured behaviour
    assert e.summary()["mandatory_declined"] == ["step:understanding.features_explained"]
    assert e.state["answer_status"]["understanding.features_explained"] == "DECLINED"


def test_s11_standard_early_endings() -> None:
    def fresh() -> Conv:
        return Conv("SFU_STANDARD", CU_C)

    c = fresh()
    c.call("report_conversation_event", event="WRONG_NUMBER")
    assert ending(c) == ("INCOMPLETE", "WRONG_PERSON", "WRONG_NUMBER")
    c = fresh()
    c.answer("NOT_AVAILABLE")
    assert ending(c) == ("INCOMPLETE", "INCOMPLETE", "NOT_AVAILABLE")
    assert c.said[-1] == "No problem. Thank you for your time."
    assert c.state["follow_up"] == {}
    c = fresh()
    c.answer("REFUSED")
    assert ending(c) == ("UNVERIFIABLE", "REFUSED", "CONSENT_REFUSED")
    c = fresh()
    c.call("report_conversation_event", event="UNSUPPORTED_LANGUAGE")
    assert ending(c) == ("INCOMPLETE", "UNSUPPORTED_LANGUAGE", "UNSUPPORTED_LANGUAGE")
    for verified in (False, True):  # a request for a person never indicates failed verification
        c = (
            fresh().run({k: SFU_C[k] for k in list(SFU_C)[: 2 if verified else 0]})
            if verified
            else fresh()
        )
        c.call("request_human_handoff", reason="CUSTOMER_REQUEST")
        assert ending(c) == ("INCOMPLETE", "INCOMPLETE", "HUMAN_HANDOFF")
        assert c.state["follow_up"] == {"handoff": "CUSTOMER_REQUEST"}
        assert c.engine.verification_status(c.state) == ("PASSED" if verified else "NOT_EVALUATED")
    c = fresh()
    c.channel("TIME_LIMIT")
    assert ending(c) == ("INCOMPLETE", "INCOMPLETE", "MAX_DURATION")
    c = fresh()
    c.channel("SILENCE")
    assert ending(c) == ("INCOMPLETE", "UNRESPONSIVE", "INACTIVITY")
    c = fresh()
    c.channel("DISCONNECT")
    assert ending(c) == ("INCOMPLETE", "INCOMPLETE", "INTERRUPTED")
    # "not a good time" is accepted only in the opening
    c = fresh().run({k: SFU_C[k] for k in list(SFU_C)[:2]})
    assert (
        c.call("report_conversation_event", event="NOT_AVAILABLE").error_code
        == "TOOL_NOT_PERMITTED"
    )
    # every end reason gives only a permitted status and disposition
    assert all(s in (None, "COMPLETE", "INCOMPLETE", "UNVERIFIABLE") for s, _ in REASONS.values())


def test_s12_missing_customer_context_is_unknown_not_false() -> None:
    replies = {k: v for k, v in SFU_C.items() if not k.startswith("next_steps")}
    replies["verification.display_name"] = "Rajesh Kumar"
    c = Conv("SFU_PRIORITY", CU_D).run(
        {
            **replies,
            "service.issue_resolved": True,
            "service.satisfaction_score": 9,
            "service.contact_again": "YES_EMAIL",
        }
    )
    assert ending(c)[0] == "COMPLETE"  # the unresolved section holds only an optional question
    section = c.state["applicability"]["section:priority"]
    assert section == {
        "result": "UNRESOLVED",
        "reason": "CONDITION_UNKNOWN",
        "cause": "INFORMATION_MISSING",
    }
    assert "priority.manager_call_wanted" not in c.asked()
    s = c.summary()
    assert [q.get("question") or q.get("section") for q in s["could_not_be_decided"]] == [
        "priority.manager_call_wanted",
        "priority",
    ]
    assert s["not_needed"] == [
        {
            "question": "service.what_could_improve",
            "title": "What could be better",
            "mandatory": False,
            "revisions": 1,
            "reason": "STEP_NOT_APPLICABLE",
        }
    ]
    rev = next(r for r in c.revisions if r["question_key"] == "priority.manager_call_wanted")
    assert (rev["answer_status"], rev["applicability"], rev["applicability_cause"]) == (
        "NOT_APPLICABLE",
        "UNRESOLVED",
        "INFORMATION_MISSING",
    )
    # with the score present the same section is decided, one way or the other
    low = copy.deepcopy(CU_D)
    low["follow_up"]["previous_score"] = 2
    d = Conv("SFU_PRIORITY", low).run({k: replies[k] for k in list(replies)[:2]})
    d.run(
        {
            "service.issue_resolved": True,
            "service.satisfaction_score": 9,
            "service.contact_again": "YES_EMAIL",
        }
    )
    assert d.key == "priority.manager_call_wanted"
    high = copy.deepcopy(CU_D)
    high["follow_up"]["previous_score"] = 8
    e = Conv("SFU_PRIORITY", high).run(
        {
            **replies,
            "service.issue_resolved": True,
            "service.satisfaction_score": 9,
            "service.contact_again": "YES_EMAIL",
        }
    )
    assert e.state["applicability"]["section:priority"]["result"] == "DOES_NOT_APPLY"


def test_s13_unresolved_mandatory_question_prevents_completion() -> None:
    replies = {k: v for k, v in PSV_A.items() if not k.startswith(("nftf", "enhanced"))}
    c = Conv("PSV_GENERAL", CU_A).run({**replies, "replacement.replaced_existing": DECLINE})
    assert ending(c) == ("INCOMPLETE", "INCOMPLETE", "MANDATORY_UNRESOLVED")
    known = c.state["applicability"]["step:replacement.downsides_explained"]
    assert known == {
        "result": "UNRESOLVED",
        "reason": "CONDITION_UNKNOWN",
        "cause": "DEPENDS_ON_ANSWERS",
    }
    assert "replacement.downsides_explained" not in c.asked()
    assert "replacement.documents_received" in c.asked()  # the conversation went on
    s = c.summary()
    assert s["mandatory_unresolved"] == ["step:replacement.downsides_explained"]
    assert s["mandatory_outstanding"] == ["step:replacement.downsides_explained"]
    assert delivered(c, "frame:closing") == 0
    assert c.engine.verification_status(c.state) == "PASSED"
    assert c.last.directive["outstanding_mandatory"] == [
        c.engine.alias["step:replacement.downsides_explained"]
    ]


def _term_check() -> cp04.Compiled:
    """S-14: a test-only survey, built here and nowhere else. PSV_GENERAL plus one section that
    applies when the (optional) policy term is 20 years or more and holds a mandatory question."""
    name, program = cp04.SURVEYS["PSV_GENERAL"]
    doc = cp04.load(cp04.EXAMPLES / name)
    doc["sections"].insert(
        len(doc["sections"]) - 1,
        {
            "alias": "long_term",
            "inline": {
                "kind": "STANDARD",
                "title": "Long-term commitment",
                "applicable_if": {
                    "fact": "input:/policy/policy_term_years",
                    "op": "gte",
                    "value": 20,
                },
                "steps": [
                    {
                        "key": "term_understood",
                        "title": "Length of the commitment understood",
                        "type": "YES_NO",
                        "prompt": {"en": "Were you told how long you are committing for?"},
                        "wording_mode": "PARAPHRASE",
                        "required": True,
                        "clarification": {"max": 1},
                        "on_decline": "CONTINUE",
                    }
                ],
            },
        },
    )
    return cp04.compile_document("PSV_TERM_CHECK", doc, program)


def test_s14_unresolved_mandatory_module_prevents_completion() -> None:
    survey = _term_check()
    c = Conv(copy.deepcopy(survey), CU_B).run(PSV_B)  # no policy term was sent
    assert ending(c) == ("INCOMPLETE", "INCOMPLETE", "MANDATORY_UNRESOLVED")
    assert c.state["applicability"]["section:long_term"] == {
        "result": "UNRESOLVED",
        "reason": "CONDITION_UNKNOWN",
        "cause": "INFORMATION_MISSING",
    }
    assert c.summary()["mandatory_unresolved"] == ["step:long_term.term_understood"]
    for years, outcome in ((25, "APPLIES"), (10, "DOES_NOT_APPLY")):
        customer = copy.deepcopy(CU_B)
        customer["policy"]["policy_term_years"] = years
        d = Conv(copy.deepcopy(survey), customer).run({**PSV_B, "long_term.term_understood": True})
        assert ending(d)[0] == "COMPLETE"
        assert d.state["applicability"]["section:long_term"]["result"] == outcome
        assert ("long_term.term_understood" in d.asked()) is (years == 25)


NEWLY: list[str] = ["step:replacement.downsides_explained"]


def test_s15_a_correction_can_make_a_skipped_question_mandatory() -> None:
    replies = {k: v for k, v in PSV_A.items() if not k.startswith(("nftf", "enhanced"))}
    first = {**replies, "replacement.replaced_existing": False}
    del first["conclusion.anything_else"]
    c = Conv("PSV_GENERAL", CU_A).run(first)
    assert c.key == "conclusion.anything_else"
    greetings = delivered(c, "frame:opening"), delivered(c, "frame:disclosure")
    gates = sum(1 for e in c.events if e["type"] == "GATE_EVALUATED")
    before = list(c.events)
    out = c.correct("replacement.replaced_existing", True)
    assert out.outcome == "ANSWER_REVISED"
    assert c.key == "replacement.downsides_explained"  # now applies, and is mandatory
    assert c.call("request_completion").error_code == "COMPLETION_REQUIREMENTS_OUTSTANDING"
    assert c.last.directive["outstanding_mandatory"] == [
        c.engine.alias["step:replacement.downsides_explained"]
    ]
    recomputed = next(e for e in c.events if e["type"] == "POSITION_RECOMPUTED")
    assert recomputed["details"]["newly_applicable"] == NEWLY
    assert recomputed["details"]["no_longer_applicable"] == []
    assert c.events[: len(before)] == before  # history is not rewritten
    c.run(replies)
    assert ending(c) == ("COMPLETE", "COMPLETED", "COMPLETED")
    asked = c.asked()
    assert asked.count("purchase.purchase_confirmed") == 1
    assert asked[-4:] == [
        "replacement.downsides_explained",
        "replacement.documents_received",
        "replacement.switch_note",
        "conclusion.anything_else",
    ]
    # nothing already said or verified was repeated
    assert (delivered(c, "frame:opening"), delivered(c, "frame:disclosure")) == greetings == (1, 1)
    assert (
        sum(
            1
            for e in c.events
            if e["type"] == "GATE_EVALUATED" and e["details"]["gate"] != "completion"
        )
        == gates
    )
    answered = [
        e
        for e in c.events
        if e["type"] == "ANSWER_RECORDED"
        and e["details"]["state"] == "step:purchase.purchase_confirmed"
    ]
    assert len(answered) == 1
    revs = [r for r in c.revisions if r["question_key"] == "replacement.replaced_existing"]
    assert [(r["revision_no"], r["answer"]["value"]) for r in revs] == [(1, False), (2, True)]
    # the reverse: an answer that no longer applies is kept, marked, and used by no condition
    d = Conv("PSV_GENERAL", CU_A).run(
        {k: v for k, v in replies.items() if k != "conclusion.anything_else"}
    )
    d.correct("replacement.replaced_existing", False)
    gone = [r for r in d.revisions if r["question_key"] == "replacement.downsides_explained"]
    assert [(r["answer_status"], r["revision_reason"]) for r in gone] == [
        ("ANSWERED", "INITIAL"),
        ("NOT_APPLICABLE", "NO_LONGER_APPLICABLE"),
    ]
    assert gone[0]["answer"]["value"] == "VERBALLY"
    assert "replacement.downsides_explained" not in d.values["answers"]
    assert d.key == "conclusion.anything_else"


def test_five_situations_stay_five_different_things() -> None:
    """AC-F006-018: answered No, declined, unclear, not applicable and never asked."""
    c = Conv("SFU_STANDARD", CU_C).run(
        {
            "opening.good_time": True,
            "verification.display_name": "Nur Aisyah Binte Rahman",
            "service.issue_resolved": True,
            "service.satisfaction_score": 9,
            "service.contact_again": UNCLEAR,
            "next_steps.next_steps_clear": DECLINE,
        }
    )
    status = c.state["answer_status"]
    assert c.values["answers"]["service.issue_resolved"] is True
    assert status["next_steps.next_steps_clear"] == "DECLINED"
    assert status["service.contact_again"] == "UNCLEAR"
    assert status["service.what_could_improve"] == "NOT_APPLICABLE"
    assert status["conclusion.anything_else"] == "NOT_ASKED"
    assert "service.contact_again" not in c.values["answers"]
    assert "next_steps.next_steps_clear" not in c.values["answers"]
    by_status = {r["question_key"]: r["answer_status"] for r in c.revisions}
    assert "conclusion.anything_else" not in by_status  # not asked: no revision at all
    assert by_status["service.contact_again"] == "UNCLEAR"


def test_low_confidence_answers_are_confirmed_before_they_are_recorded() -> None:
    c = Conv("SFU_STANDARD", CU_C).run({k: SFU_C[k] for k in list(SFU_C)[:2]})
    out = c.answer(False, confidence="LOW")
    assert out.outcome == "CONFIRMATION_REQUIRED"
    assert out.directive["awaiting"] == "CONFIRMATION"
    assert out.directive["say"] == []
    assert c.state["answer_status"]["service.issue_resolved"] == "NOT_ASKED"
    assert not [r for r in c.revisions if r["question_key"] == "service.issue_resolved"]
    out = c.answer(False, confidence="LOW", customer_confirmed=True)
    assert out.outcome == "ANSWER_RECORDED"
    rev = c.revisions[-1]
    assert rev["revision_reason"] == "CONFIRMED_AFTER_LOW_CONFIDENCE"
    assert rev["answer"]["customer_confirmed"] is True


def test_unavailability_is_never_recorded_as_a_refusal() -> None:
    """Q4-6 (Milestone 1 closure): "not a good time" and refusal are different endings in the
    snapshot and in execution, wherever the customer says so."""
    for code in cp04.SURVEYS:
        snap = cp04.compiled(code).snapshot
        for s in snap["states"]:
            if s["stage"] != "OPENING":
                continue
            routed = [t["to"] for t in s["transitions"] if t["kind"] == "ROUTE"]
            assert "end:END_REFUSED" not in routed, (code, s["id"])
    # the opening question: the customer cannot talk now
    a = Conv("PSV_GENERAL", CU_A).run({"opening.good_time": False})
    assert ending(a) == ("INCOMPLETE", "INCOMPLETE", "NOT_AVAILABLE")
    assert a.ended is not None
    assert a.ended["at"] == "end:NOT_AVAILABLE"
    assert a.said[-1] == "No problem. Thank you for your time."
    assert a.state["follow_up"] == {}  # nothing is booked or promised
    # the consent question: "not a good time"
    b = Conv("PSV_GENERAL", CU_A)
    b.answer("NOT_AVAILABLE")
    assert ending(b) == ("INCOMPLETE", "INCOMPLETE", "NOT_AVAILABLE")
    # the consent question: the customer does not agree. This is a refusal.
    c = Conv("PSV_GENERAL", CU_A)
    c.answer("REFUSED")
    assert ending(c)[1:] == ("REFUSED", "CONSENT_REFUSED")
    assert c.ended is not None
    assert c.ended["at"] == "end:END_REFUSED"
    # a refusal reported later in the conversation stays a refusal
    d = Conv("PSV_GENERAL", CU_A).run({"opening.good_time": True})
    d.call("report_conversation_event", event="CUSTOMER_REFUSED")
    assert ending(d)[1:] == ("REFUSED", "CUSTOMER_REFUSED")
    # the customer asks to be called back: recorded as a request, still not a refusal
    e = Conv("PSV_GENERAL", CU_A).run({"opening.good_time": True})
    e.call("request_callback", preferred_time_text="tomorrow afternoon")
    assert ending(e)[1:] == ("CALLBACK_REQUESTED", "CALLBACK_REQUESTED")


def test_failed_verification_ends_with_a_marked_placeholder_and_discloses_nothing() -> None:
    """Milestone 1 closure: the privacy gate holds, and the ending wording is a clearly marked
    placeholder (no approved wording exists; GAP-5, OD-002)."""
    c = Conv("PSV_GENERAL", CU_B).run({"opening.good_time": True})
    for _ in range(2):
        assert c.key == "verification.full_name"
        c.answer("William Lim")
    assert ending(c) == ("UNVERIFIABLE", "IDENTITY_UNVERIFIED", "IDENTITY_FAILED")
    assert c.said[-1].startswith("[Placeholder wording pending OD-002]")
    spoken = " ".join(c.said)
    for protected in ("Lim Wei Jie", "purchase", "12 December", "PAR", "policy"):
        assert protected not in spoken
    assert "purchase.purchase_confirmed" not in c.asked()
    assert c.state["gates"]["identity"] == "FAILED"

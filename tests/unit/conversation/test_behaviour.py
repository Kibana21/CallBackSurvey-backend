"""Covers AC-F006-006 (the part the engine enforces) / TC-F006-006: conversation behaviour
requirements BEH-004, 005, 006, 008, 009, 010, 012 and 013 as deterministic checks on the
engine's directives, and BEH-001, 002, 011 as content of the compiled agent instructions.
(BEH-003 is English only. How a model phrases things is not testable before a model exists.)"""

from __future__ import annotations

import json

from callbacksurvey.modules.conversation import snapshot as snapshots
from tests.support import cp04
from tests.support.cp04 import CU_A, CU_C, Conv
from tests.unit.conversation.test_engine_golden import PSV_A, SFU_C


def test_beh_004_one_question_at_a_time_in_the_backends_order() -> None:
    c = Conv("PSV_ILP_NFTF", CU_A)
    order: list[str] = []
    while c.ended is None:
        d = c.last.directive
        assert d["awaiting"] == "CUSTOMER_RESPONSE"
        assert isinstance(d["question"], dict)  # exactly one question per directive
        prompts = [s for s in d["say"] if s["purpose"] in ("prompt", "consent_check")]
        assert len(prompts) <= 1
        if c.at == "gate:disclosure":
            c.answer("AGREED")
        else:
            order.append(c.key)
            c.answer(PSV_A[c.key])
    assert order == list(PSV_A)  # survey order; the agent never chooses


def test_beh_005_and_011_nothing_internal_or_on_file_is_ever_given() -> None:
    c = Conv("PSV_ILP_NFTF", CU_A).run(PSV_A)
    rules = {r["code"] for r in c.compiled.snapshot["agent"]["platform_rules"]}
    assert {
        "NOT_HUMAN",
        "NO_SECRETS",
        "NO_INTERNALS",
        "ONE_QUESTION",
        "RECORD_FIRST",
        "NO_EXPECTED_ANSWERS",
    } <= rules
    said = " ".join(c.said)
    for word in (*snapshots.TOOLS, "candidate_flag", "RED_FLAG", "CONCERN", "rubric", "score"):
        assert word not in said
    assert "Tan Mei Ling" not in said
    assert "ANNUAL" not in said
    assert "password" not in said.lower()
    assert "one-time" not in said.lower()


def test_beh_006_009_013_bounded_follow_up_filler_and_no_repetition() -> None:
    c = Conv("SFU_STANDARD", CU_C).run({k: SFU_C[k] for k in list(SFU_C)[:2]})
    greeting = c.said[0]
    question = "Was your request fully resolved?"
    assert c.said.count(question) == 1
    for _ in range(3):
        c.unclear("FILLER")  # filler is never an answer and uses no follow-up
    assert c.state["clarifications"] == {}
    assert c.state["answer_status"]["service.issue_resolved"] == "NOT_ASKED"
    c.unclear()  # one gentle follow-up is allowed: its own wording, not the question again
    assert c.said[-1] == "Sorry, I did not catch that. Could you say it again?"
    assert c.said.count(question) == 1
    c.unclear()  # the limit: recorded as unclear, and the conversation moves on
    assert c.state["answer_status"]["service.issue_resolved"] == "UNCLEAR"
    c.run(SFU_C)
    assert c.said.count(greeting) == 1  # the introduction is never repeated


def test_beh_008_a_declined_question_is_recorded_as_declined_with_no_flag() -> None:
    c = Conv("SFU_STANDARD", CU_C).run({k: SFU_C[k] for k in list(SFU_C)[:3]})
    c.decline()
    rev = c.revisions[-1]
    assert (rev["question_key"], rev["answer_status"], rev["answer"]) == (
        "service.satisfaction_score",
        "DECLINED",
        None,
    )
    assert "service.satisfaction_score" not in c.values["flags"]
    assert c.ended is None  # optional: the conversation continues


def test_beh_007_010_wording_comes_only_from_authored_content() -> None:
    """Everything the engine says is wording of the compiled snapshot, with permitted customer
    fields filled in. Nothing is invented; the closing promises nothing."""
    c = Conv("SFU_STANDARD", CU_C).run(SFU_C)
    authored = json.dumps(c.compiled.snapshot)
    for text in c.said:
        if "SR-204518" in text:
            assert text == "Your request SR-204518 was closed on 18 December 2026."
            continue
        assert json.dumps(text)[1:-1] in authored, text
    assert c.said[-1] in (
        "Thank you for your time. Goodbye.",
        "Thank you. A colleague may follow up with you. Goodbye.",
    )
    assert "refund" not in c.said[-1].lower()
    assert "guarantee" not in c.said[-1].lower()


def test_beh_012_the_next_wording_exists_only_in_the_result_of_the_recording_call() -> None:
    c = Conv("SFU_STANDARD", CU_C).run({k: SFU_C[k] for k in list(SFU_C)[:2]})
    before = c.call("get_conversation_state").directive
    next_question = "On a scale from zero to ten"
    assert next_question not in json.dumps(before)  # not known to the agent before it records
    out = c.answer(False)
    assert out.outcome == "ANSWER_RECORDED"
    assert next_question in json.dumps(out.directive)  # it arrives with the confirmation
    rejected = c.call("submit_answer", state_id=c.alias, status="ANSWERED", value=99)
    assert rejected.result == "REJECTED"  # a failed recording never yields a further question
    assert "What could we have done better" not in json.dumps(rejected.directive)


def test_static_the_conversation_package_opens_no_connection_and_names_no_fixture() -> None:
    """AC-F006-051 (static part): no provider SDK, no network client, nothing program-specific."""
    import ast
    from pathlib import Path

    root = Path(snapshots.__file__).parent
    banned = {
        "httpx",
        "requests",
        "aiohttp",
        "socket",
        "urllib",
        "google",
        "genai",
        "openai",
        "anthropic",
        "twilio",
        "redis",
        "taskiq",
        "websockets",
    }
    for path in root.glob("*.py"):
        source = path.read_text()
        for node in ast.walk(ast.parse(source)):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module]
                if isinstance(node, ast.ImportFrom) and node.module
                else []
            )
            assert not [n for n in names if n.split(".")[0] in banned], path.name
        for word in ("PSV_", "SFU_", "ILP", "insurance", "premium", "policy_"):
            assert word not in source, (path.name, word)
    modules = [
        "__init__", "answers", "context", "engine", "interface", "models", "service",
        "snapshot", "tools", "views",
    ]  # fmt: skip
    assert sorted(p.stem for p in root.glob("*.py")) == modules
    assert cp04.SURVEYS  # the fixtures live in the specs and in tests only

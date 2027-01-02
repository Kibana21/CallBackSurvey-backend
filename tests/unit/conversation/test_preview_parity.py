"""Covers AC-F006-052 / TC-F006-052 (parity part): the accepted CP-03 preview and the engine
give the same questions and the same skips for the same customer and answers.

One documented difference is asserted explicitly instead of being hidden: completion (approved
by the owner on 2 Jan 2027). The static preview does not evaluate the completion check, so where
a mandatory question is unclear or its applicability could not be decided it shows the walk
reaching the closing; the engine ends as incomplete.

Two earlier differences were removed on 2 Jan 2027 by owner-authorised corrections to the
preview (Milestone 1 closure): an unresolved calculated field now "could not be determined" in
both (finding F-1), and an opening answer that ends the conversation is "not a good time" in
both, never a refusal (Q4-6). The engine was not changed to match the preview."""

from __future__ import annotations

from typing import Any

import pytest

from callbacksurvey.modules.surveys import preview
from callbacksurvey.modules.surveys.model import as_dict
from tests.support import cp04
from tests.support.cp04 import CU_A, CU_B, CU_C, CU_D, DECLINE, UNCLEAR, Conv
from tests.unit.conversation.test_engine_golden import PSV_A, PSV_B, SFU_C

GENERAL_A = {k: v for k, v in PSV_A.items() if not k.startswith(("nftf", "enhanced"))}
SFU_D = {**{k: v for k, v in SFU_C.items() if not k.startswith("next_steps")},
         "verification.display_name": "Rajesh Kumar", "service.issue_resolved": True,
         "service.satisfaction_score": 9, "service.contact_again": "YES_EMAIL"}  # fmt: skip
ENDINGS = {  # engine (run status, end reason) -> what the preview calls the same ending
    ("COMPLETE", "COMPLETED"): "CONCLUSION",
    ("UNVERIFIABLE", "ESSENTIAL_QUESTION_DECLINED"): "END_UNVERIFIABLE",
    ("INCOMPLETE", "QUESTION_DECLINED_HANDOFF"): "HANDOFF",
    ("INCOMPLETE", "ROUTED_TO_ENDING"): "END_REFUSED",
    ("INCOMPLETE", "NOT_AVAILABLE"): "NOT_AVAILABLE",
}
DETAILED = {
    **GENERAL_A,
    "enhanced.decided_freely": False,
    "enhanced.pressure_note": "He said the offer ended today.",
}
LOW_SCORE = {**CU_D, "follow_up": {"topics": ["SATISFACTION"], "previous_score": 2}}
PRIORITY = {**SFU_D, "priority.manager_call_wanted": True}
DECLINED_REPLACEMENT = {**GENERAL_A, "replacement.replaced_existing": DECLINE}
CASES: list[tuple[str, str, dict[str, Any], dict[str, Any], str | None]] = [
    ("s01", "PSV_ILP_NFTF", CU_A, PSV_A, None),
    ("s02", "SFU_STANDARD", CU_C, SFU_C, None),
    ("s03-b", "PSV_GENERAL", CU_B, PSV_B, None),
    ("s03-a", "PSV_GENERAL", CU_A, GENERAL_A, None),
    ("s07-a", "SFU_STANDARD", CU_C, {**SFU_C, "service.contact_again": "NO"}, None),
    ("s07-b", "PSV_GENERAL", CU_A, {**GENERAL_A, "replacement.replaced_existing": False}, None),
    ("s07-c", "SFU_STANDARD", CU_C, {"opening.good_time": False}, None),
    ("s10-b", "PSV_GENERAL", CU_B, {**PSV_B, "purchase.purchase_confirmed": DECLINE}, None),
    ("s10-c", "SFU_STANDARD", CU_C, {**SFU_C, "service.issue_resolved": DECLINE}, None),
    ("s10-e", "PSV_GENERAL", CU_B, {**PSV_B, "understanding.features_explained": DECLINE}, None),
    ("detailed", "PSV_DETAILED", CU_A, DETAILED, None),
    ("enhanced", "PSV_ENHANCED", CU_B, PSV_B, None),
    ("priority-low", "SFU_PRIORITY", LOW_SCORE, PRIORITY, None),
    ("s09", "SFU_STANDARD", CU_C, {**SFU_C, "service.issue_resolved": UNCLEAR}, "COMPLETION"),
    ("s13", "PSV_GENERAL", CU_A, DECLINED_REPLACEMENT, "COMPLETION"),
    ("s12", "SFU_PRIORITY", CU_D, SFU_D, None),
]  # fmt: skip


def walk(code: str, customer: dict[str, Any], replies: dict[str, Any]) -> preview.Walk:
    c = cp04.compiled(code)
    sample = {
        k: (
            {"status": "DECLINED"} if v is DECLINE else {"status": "UNCLEAR"} if v is UNCLEAR else v
        )
        for k, v in replies.items()
    }
    assert preview.answer_errors(c.sections, sample) == []
    ref = as_dict(c.document.get("profile"))
    return preview.walk(
        sections=c.sections,
        profile=c.profile,
        overrides=as_dict(ref.get("overrides")),
        program=c.program,
        exposure={str(k): str(v) for k, v in as_dict(c.document.get("variable_exposure")).items()},
        fallbacks=as_dict(c.document.get("token_fallbacks")),
        variables=customer,
        sample_answers=sample,
        identity_gate=None,
        language="en",
    )


@pytest.mark.parametrize(
    ("name", "code", "customer", "replies", "difference"), CASES, ids=[c[0] for c in CASES]
)
def test_preview_and_engine_agree(
    name: str, code: str, customer: dict[str, Any], replies: dict[str, Any], difference: str | None
) -> None:
    shown = walk(code, customer, replies)
    run = Conv(code, customer).run(replies)
    assert run.ended is not None
    # 1. the same questions, in the same order
    asked = [
        f"{t['section_alias']}.{t['step_key']}" for t in shown.turns if "sample_answer_used" in t
    ]
    assert run.asked() == asked
    # 2. the same skipped questions, for the same reasons. The preview reports a whole section
    #    once; the engine records each of its questions: both are compared question by question.
    questions: dict[str, list[str]] = {
        s["section"]: [] for s in run.compiled.snapshot["states"] if s["type"] == "question"
    }
    for s in run.compiled.snapshot["states"]:
        if s["type"] == "question":
            questions[s["section"]].append(s["id"].removeprefix("step:"))
    every = [key for keys in questions.values() for key in keys]
    skipped: dict[str, str] = {}
    for item in shown.skipped:
        if item["reason"] == "AFTER_END":
            continue
        if item["step_key"] is None:
            for key in questions.get(item["section_alias"], []):
                skipped[key] = item["reason"]
        elif f"{item['section_alias']}.{item['step_key']}" in every:
            skipped[f"{item['section_alias']}.{item['step_key']}"] = item["reason"]
    engine_skipped: dict[str, str] = {}
    for sid, known in run.state["applicability"].items():
        key = sid.removeprefix("step:")
        if key in every and (known["result"] != "APPLIES" or known["reason"] == "ROUTED_PAST"):
            engine_skipped[key] = known["reason"]
    assert engine_skipped == skipped
    if name == "s12":
        # F-1, corrected 2 Jan 2027: a section that depends on an unresolved calculated field
        # "could not be determined" in both. Neither reports it as "does not apply".
        assert skipped["priority.manager_call_wanted"] == "CONDITION_UNKNOWN"
        known = run.state["applicability"]["section:priority"]
        assert (known["result"], known["cause"]) == ("UNRESOLVED", "INFORMATION_MISSING")
    # 3. the same ending, apart from the completion check the preview does not make
    ended = run.ended
    if difference == "COMPLETION":
        assert shown.ended_at == "CONCLUSION"
        assert ended["run_status"] == "INCOMPLETE"
        assert ended["end_reason"] in ("MANDATORY_OUTSTANDING", "MANDATORY_UNRESOLVED")
    else:
        assert ENDINGS[(ended["run_status"], ended["end_reason"])] == shown.ended_at


def test_preview_module_still_uses_the_shared_rules() -> None:
    """D4-03: one implementation of each rule, used by both."""
    from callbacksurvey.modules.conversation import engine
    from callbacksurvey.modules.surveys import shared

    used_by_preview, used_by_engine = vars(preview), vars(engine)
    assert used_by_preview["_matches"] is shared.matches is used_by_engine["matches"]
    assert used_by_preview["_format"] is shared.format_value is used_by_engine["format_value"]
    assert used_by_preview["_answer_ok"] is shared.answer_ok
    assert used_by_preview["_flagged"] is shared.flagged

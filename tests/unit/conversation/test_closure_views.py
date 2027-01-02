"""Covers the backend part of AC-F006-064, 075, 076 and 077 (CP-04 Milestone 3 closure, owner
instruction of 2 Jan 2027):

- the path of a test is marked by stable, version-scoped references, so questions that share a
  title (in several sections, and across modules) are never confused, and a correction moves
  the marks without removing what was recorded;
- the summary places every question in exactly one of asked, not applicable, applicability
  unresolved, not reached; an unresolved section and the questions inside it are not counted
  twice; a zero never implies anything about another count;
- a conversation that ended early claims nothing about questions it never evaluated;
- a finished verification part is not a verified customer.

No database and no model: the real compiler and engine in memory."""

from __future__ import annotations

from typing import Any

from callbacksurvey.modules.conversation import context as contexts
from callbacksurvey.modules.conversation import views
from tests.support import cp04
from tests.support.cp04 import CU_C, CU_D, Conv

SAME = "Anything to add"


def _duplicates() -> cp04.Compiled:
    """The standard follow-up survey with ONE title used by three questions: an inline question
    of the survey (renamed in the authored document, then compiled), and a question of each of
    two different modules (renamed in the compiled copy, because module files are shared by
    other tests). Built here, in memory, and nowhere else."""
    name, program = cp04.SURVEYS["SFU_STANDARD"]
    document = cp04.load(cp04.EXAMPLES / name)
    inline = next(s for s in document["sections"] if s["alias"] == "next_steps")["inline"]
    next(q for q in inline["steps"] if q["key"] == "next_steps_clear")["title"] = SAME
    compiled = cp04.compile_document("SFU_STANDARD", document, program)
    for state in compiled.snapshot["states"]:
        if state["id"] in ("step:service.contact_again", "step:conclusion.anything_else"):
            state["title"] = SAME
    return compiled


def _questions(outline: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        q
        for s in outline["steps"]
        if s["kind"] == "SECTION"
        for q in s["steps"]
        if q["kind"] == "QUESTION"
    ]


def test_questions_that_share_a_title_are_marked_apart_on_the_path() -> None:
    compiled = _duplicates()
    outline = contexts.render_outline(compiled.snapshot)
    same = [q for q in _questions(outline) if q["title"] == SAME]
    assert len(same) == 3
    assert len({q["ref"] for q in same}) == 3
    conv = Conv(compiled, CU_C)
    conv.run(
        {
            "opening.good_time": True,
            "verification.display_name": "Nur Aisyah Binte Rahman",
            "service.issue_resolved": True,
            "service.satisfaction_score": 9,
            "service.contact_again": "YES_PHONE",
        }
    )
    path = views.path(conv.engine, conv.state)
    alias = conv.engine.alias
    first, second, third = (
        alias["step:service.contact_again"],
        alias["step:next_steps.next_steps_clear"],
        alias["step:conclusion.anything_else"],
    )
    # By title the three cannot be told apart: the old contract would have marked all three.
    assert path["asked"].count(SAME) == 1
    assert path["current"] == SAME
    # By reference each has exactly one place: one asked, one current, one not yet reached.
    assert first in path["asked_refs"]
    assert path["current_ref"] == second
    for refs in (path["asked_refs"], path["not_asked_refs"], path["could_not_be_decided_refs"]):
        assert third not in refs
        assert second not in refs
    # Every reference on the path is a question of the flow, and none is in two lists.
    known = {q["ref"] for q in _questions(outline)}
    lists = [path["asked_refs"], path["not_asked_refs"], path["could_not_be_decided_refs"]]
    assert set().union(*lists) <= known
    assert sum(len(x) for x in lists) == len(set().union(*lists))
    # Sections are named by reference too, and agree with the progress of the test.
    sections = {s["ref"]: s["status"] for s in path["sections"]}
    assert set(sections) == {s["ref"] for s in outline["steps"] if s["kind"] == "SECTION"}
    assert sections["service"] == "DONE"
    assert sections["next_steps"] == "CURRENT"
    assert sections["conclusion"] == "UPCOMING"


def test_a_correction_moves_the_path_and_keeps_what_was_recorded() -> None:
    conv = Conv("SFU_STANDARD", CU_C)
    conv.run(
        {
            "opening.good_time": True,
            "verification.display_name": "Nur Aisyah Binte Rahman",
            "service.issue_resolved": True,
            "service.satisfaction_score": 9,
            "service.contact_again": "YES_PHONE",
        }
    )
    alias = conv.engine.alias
    skipped = alias["step:service.what_could_improve"]
    assert skipped in views.path(conv.engine, conv.state)["not_asked_refs"]
    conv.correct("service.satisfaction_score", 3)  # now "What could be better" applies
    path = views.path(conv.engine, conv.state)
    assert skipped not in path["not_asked_refs"]
    assert path["current_ref"] == skipped
    assert alias["step:service.satisfaction_score"] in path["asked_refs"]
    # The first answer is still on record: two revisions of the score, nothing removed.
    scores = [r for r in conv.revisions if r["question_key"] == "service.satisfaction_score"]
    assert [r["revision_no"] for r in scores] == [1, 2]
    revisions = [
        {**r, "answer": {"value": r.get("value")} if r.get("value") is not None else None}
        for r in conv.revisions
    ]
    summary = views.summary(conv.engine, conv.state, conv.values, revisions)
    row = next(q for q in summary["questions_asked"] if q["question"] == "Satisfaction score")
    assert row["answer_label"] == "3"
    assert row["changed_label"]
    assert summary["counts"]["changed"] == 1


def _partition(summary: dict[str, Any]) -> None:
    """Every question of the survey is counted exactly once."""
    c = summary["counts"]
    assert c["asked"] == c["answered"] + c["declined"] + c["unclear"]
    assert (
        c["asked"]
        + c["not_applicable"]
        + c["unresolved_questions"]
        + c["unresolved_questions_in_those_sections"]
        + c["not_reached"]
        == c["questions_in_survey"]
    )
    assert c["asked"] == len(summary["questions_asked"])
    assert c["not_applicable"] == len(summary["not_needed"])
    assert c["not_reached"] == len(summary["not_reached"])
    rows = summary["could_not_be_decided"]
    assert c["unresolved_sections"] == sum(1 for r in rows if r["question"] is None)
    assert c["unresolved_questions"] + c["unresolved_questions_in_those_sections"] == sum(
        1 for r in rows if r["question"] is not None
    )


def test_an_unresolved_section_is_not_counted_twice_and_zero_implies_nothing() -> None:
    """The contradiction of screenshot 432: "Not needed · 0, every question applied" beside
    "Could not be determined · 2" for one section and its one question."""
    conv = Conv("SFU_PRIORITY", CU_D)  # no previous score: the priority section is unresolved
    conv.run(
        {
            "opening.good_time": True,
            "verification.display_name": "Rajesh Kumar",
            "service.issue_resolved": True,
            "service.satisfaction_score": 9,
            "service.contact_again": "YES_EMAIL",
            "conclusion.anything_else": "No.",
        }
    )
    summary = views.summary(conv.engine, conv.state, conv.values)
    _partition(summary)
    counts = summary["counts"]
    assert summary["result"] == {
        "test_ran": True,
        "conversation_completed": True,  # optional applicability unresolved does not block
        "verification": "PASSED",
        "evaluation": "NOT_PERFORMED_IN_A_TEST",
    }
    assert (counts["unresolved_sections"], counts["unresolved_questions"]) == (1, 0)
    assert counts["unresolved_questions_in_those_sections"] == 1
    assert counts["mandatory_outstanding"] == 0
    section = next(r for r in summary["could_not_be_decided"] if r["question"] is None)
    inside = next(r for r in summary["could_not_be_decided"] if r["question"] is not None)
    assert section["questions_inside"] == 1
    assert inside["within_unresolved_section"] is True
    # One question was not applicable for another reason here; the point is that the two
    # counts are independent and neither list holds the other's rows.
    unresolved = {r["question"] for r in summary["could_not_be_decided"]}
    assert not unresolved & {r["question"] for r in summary["not_needed"]}
    assert not unresolved & {r["question"] for r in summary["questions_asked"]}
    part = next(s for s in summary["sections"] if s.get("ref") == "priority")
    assert part["status"] == "COULD_NOT_BE_DECIDED"
    assert part["questions"]["unresolved"] == 1
    assert part["questions"]["to_ask"] == 0


def test_an_early_ending_claims_nothing_about_questions_never_reached() -> None:
    conv = Conv("SFU_STANDARD", CU_C)
    conv.run(
        {
            "opening.good_time": True,
            "verification.display_name": "Nur Aisyah Binte Rahman",
            "service.issue_resolved": False,
        }
    )
    conv.call("request_callback")
    assert conv.ended is not None
    summary = views.summary(conv.engine, conv.state, conv.values)
    _partition(summary)
    counts = summary["counts"]
    assert summary["result"]["conversation_completed"] is False
    assert summary["result"]["test_ran"] is True  # the test worked; the conversation stopped
    assert summary["result"]["verification"] == "PASSED"
    assert counts["asked"] == 3
    assert counts["not_reached"] == 5
    assert counts["not_applicable"] == 0
    assert summary["not_needed"] == []
    assert {r["question"] for r in summary["not_reached"]} >= {"Satisfaction score"}
    by_ref = {s.get("ref"): s for s in summary["sections"]}
    assert by_ref["service"]["status"] == "ENDED_HERE"
    assert by_ref["service"]["detail"] == "1 answered · 3 not reached"
    assert by_ref["next_steps"]["status"] == "NOT_REACHED"
    assert "detail" not in by_ref["next_steps"]


def test_a_finished_verification_part_is_not_a_verified_customer() -> None:
    conv = Conv("SFU_STANDARD", CU_C)
    conv.run({"opening.good_time": True})
    conv.answer("Someone Else")
    conv.answer("Someone Else Again")
    assert conv.ended is not None
    assert conv.ended["end_reason"] == "IDENTITY_FAILED"
    steps = views.progress_steps(conv.engine, conv.state)
    part = next(s for s in steps if s.get("ref") == "verification")
    assert part["verification"] == "FAILED"
    assert part["detail"] == "Could not verify"
    summary = views.summary(conv.engine, conv.state, conv.values)
    _partition(summary)
    assert summary["result"] == {
        "test_ran": True,
        "conversation_completed": False,
        "verification": "FAILED",
        "evaluation": "NOT_PERFORMED_IN_A_TEST",
    }
    assert summary["verification"]["status"] == "FAILED"
    text = str(summary) + str(steps)
    assert "Nur Aisyah" not in text
    assert "Someone Else" not in text
    # Nothing after verification was evaluated, so nothing is said to apply or not to apply.
    assert summary["not_needed"] == []
    assert summary["counts"]["not_reached"] >= 5

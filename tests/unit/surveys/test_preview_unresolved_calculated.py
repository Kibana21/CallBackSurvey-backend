"""Covers AC-F004-045 (preview skip reasons) and AC-F006-052, for the correction to the accepted
CP-03 preview authorised by the owner on 2 Jan 2027 (CP-04 finding F-1): a section or question
whose condition depends on a calculated field that no rule resolved "could not be determined"
(CONDITION_UNKNOWN). It is never reported as "does not apply". The three outcomes stay distinct:
applies, does not apply, could not be determined."""

from __future__ import annotations

from typing import Any

from callbacksurvey.modules.surveys import preview
from callbacksurvey.modules.surveys.model import as_dict
from tests.support import cp04
from tests.support.cp04 import CU_D

ANSWERS: dict[str, Any] = {
    "opening.good_time": True,
    "verification.display_name": "Rajesh Kumar",
    "service.issue_resolved": True,
    "service.satisfaction_score": 9,
    "service.contact_again": "YES_EMAIL",
    "priority.manager_call_wanted": True,
    "conclusion.anything_else": "No.",
}


def shown(customer: dict[str, Any]) -> dict[str, str]:
    c = cp04.compiled("SFU_PRIORITY")
    ref = as_dict(c.document.get("profile"))
    walk = preview.walk(
        sections=c.sections,
        profile=c.profile,
        overrides=as_dict(ref.get("overrides")),
        program=c.program,
        exposure={str(k): str(v) for k, v in as_dict(c.document.get("variable_exposure")).items()},
        fallbacks=as_dict(c.document.get("token_fallbacks")),
        variables=customer,
        sample_answers=ANSWERS,
        identity_gate=None,
        language="en",
    )
    asked = {t["section_alias"] for t in walk.turns if "sample_answer_used" in t}
    skipped = {s["section_alias"]: s["reason"] for s in walk.skipped if s["step_key"] is None}
    return {"priority": "APPLIES" if "priority" in asked else skipped["priority"]}


def test_the_three_outcomes_are_distinct_in_the_preview() -> None:
    low = {**CU_D, "follow_up": {"topics": ["SATISFACTION"], "previous_score": 2}}
    high = {**CU_D, "follow_up": {"topics": ["SATISFACTION"], "previous_score": 9}}
    assert shown(low) == {"priority": "APPLIES"}
    assert shown(high) == {"priority": "MODULE_NOT_APPLICABLE"}  # definitively does not apply
    assert shown(CU_D) == {"priority": "CONDITION_UNKNOWN"}  # no previous score: not decidable

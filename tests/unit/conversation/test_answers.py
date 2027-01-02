"""Covers AC-F006-016 / TC-F006-016: every proposed answer is checked against the question's
type, permitted values and limits; an error is a code and never echoes the value."""

from __future__ import annotations

from typing import Any

import pytest

from callbacksurvey.modules.conversation import answers, tools

YES_NO = {"type": "YES_NO", "statuses": []}
CHOICE = {"type": "SINGLE_CHOICE", "options": [{"value": "A"}, {"value": "B"}]}
MULTI = {"type": "MULTI_SELECT", "options": [{"value": "A"}, {"value": "B"}, {"value": "C"}],
         "min_selected": 1, "max_selected": 2}  # fmt: skip
INT = {"type": "NUMBER", "number_kind": "INTEGER", "minimum": "0", "maximum": "10"}
DEC = {"type": "NUMBER", "number_kind": "DECIMAL", "minimum": "0.5", "maximum": "100"}
TEXT = {"type": "FREE_TEXT", "max_length": 10}


@pytest.mark.parametrize(
    ("expected", "value", "normalised"),
    [
        (YES_NO, True, True),
        (YES_NO, False, False),
        (CHOICE, "B", "B"),
        (MULTI, ["C", "A"], ["A", "C"]),
        (INT, 0, 0),
        (INT, 10, 10),
        (INT, "7", 7),
        (DEC, "0.50", "0.50"),
        (DEC, 3, "3"),
        (TEXT, "  hello \x07 ", "hello"),
    ],
)
def test_valid_values_are_accepted_and_normalised(
    expected: dict[str, Any], value: Any, normalised: Any
) -> None:
    assert answers.validate(expected, value) == (normalised, None)


@pytest.mark.parametrize(
    ("expected", "value", "code"),
    [
        (YES_NO, "yes", "type"),
        (YES_NO, 1, "type"),
        (CHOICE, "C", "enum"),
        (CHOICE, True, "type"),
        (MULTI, [], "min_items"),
        (MULTI, ["A", "B", "C"], "max_items"),
        (MULTI, ["A", "A"], "unique_items"),
        (MULTI, ["Z"], "enum"),
        (MULTI, "A", "type"),
        (INT, -1, "minimum"),
        (INT, 11, "maximum"),
        (INT, "3.5", "type"),
        (INT, True, "type"),
        (INT, "ten", "type"),
        (DEC, "0.49", "minimum"),
        (DEC, "NaN", "type"),
        (TEXT, "eleven chars", "max_length"),
        (TEXT, "   ", "min_length"),
        (TEXT, 5, "type"),
    ],
)
def test_invalid_values_are_refused_with_a_code(
    expected: dict[str, Any], value: Any, code: str
) -> None:
    assert answers.validate(expected, value) == (None, code)


def test_tool_call_shape_is_checked_before_anything_else() -> None:
    ok = tools.check(
        "submit_answer", "c-1", "t-0001", {"state_id": "s010", "status": "ANSWERED", "value": 1}
    )
    assert ok == []
    assert tools.check("delete_everything", "c-1", "t-0001", {}) == [
        {"pointer": "/tool", "code": "enum"}
    ]
    errors = tools.check(
        "submit_answer",
        "bad id with spaces",
        None,
        {"state_id": "step:service.issue_resolved", "status": "MAYBE", "extra": 1},
    )
    assert {(e["pointer"], e["code"]) for e in errors} == {
        ("/call_id", "pattern"),
        ("/turn_token", "pattern"),
        ("/extra", "unknown_field"),
        ("/state_id", "pattern"),  # a canonical state id is never accepted from an agent
        ("/status", "enum"),
    }
    assert tools.check("request_callback", "c", "t-1", {"preferred_time_text": "x" * 201}) == [
        {"pointer": "/preferred_time_text", "code": "max_length"}
    ]
    assert tools.check("submit_answer", "c", "t-1", "not an object")[-1]["code"] == "type"
    # the proposed contract in the specs and the implemented checks name the same tools
    from tests.support import cp04

    contract = cp04.load(cp04.CONTRACTS / "conversation-schemas" / "conversation-tools.v1.json")
    assert {t["name"] for t in contract["tools"]} == set(tools.SPEC)
    for t in contract["tools"]:
        declared = set(t["input_schema"]["properties"]) - {"call_id", "turn_token"}
        assert declared == set(tools.SPEC[t["name"]]), t["name"]

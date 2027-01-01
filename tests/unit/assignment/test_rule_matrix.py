"""Covers AC-F005-004 / TC-F005-004 (every operator on its type, through a selection rule: true,
false and absent; type, value, range, depth and size defects) and AC-F005-005 / TC-F005-005
(decimal customer fields compared exactly through a selection rule; an unmarked text field
accepts only text comparisons). Pure functions over a synthetic program with one customer field
of every type; nothing here belongs to a real program."""

from __future__ import annotations

from typing import Any

import pytest

from callbacksurvey.modules.assignment import engine
from callbacksurvey.modules.configuration import facts
from callbacksurvey.modules.configuration import validation as lint
from tests.support.cp02 import SPECS

DECIMAL = r"^[0-9]{1,24}(\.[0-9]{1,2})?$"


def _leaf(title: str, **more: Any) -> dict[str, Any]:
    return {"title": title, "x-classification": "INTERNAL", **more}


SCHEMA: dict[str, Any] = {
    "type": "object",
    "title": "Synthetic program with one customer field of every type",
    "additionalProperties": False,
    "properties": {
        "kind": _leaf("Kind", type="string", enum=["A", "B", "C"]),
        "note": _leaf("Note", type="string", maxLength=40),
        "count": _leaf("Count", type="integer", minimum=0, maximum=10),
        "amount": _leaf("Amount", type="string", pattern=DECIMAL, **{"x-value-type": "decimal"}),
        "amount_text": _leaf("Amount as text", type="string", pattern=DECIMAL),
        "flag": _leaf("Flag", type="boolean"),
        "day": _leaf("Day", type="string", format="date"),
        "at": _leaf("Moment", type="string", format="date-time"),
        "tags": {
            "type": "array",
            "title": "Tags",
            "maxItems": 5,
            "items": _leaf("Tag", type="string", enum=["X", "Y", "Z"]),
        },
        "items": {
            "type": "array",
            "title": "Items",
            "maxItems": 5,
            "items": {
                "type": "object",
                "title": "Item",
                "additionalProperties": False,
                "properties": {
                    "code": _leaf("Code", type="string", maxLength=8),
                    "qty": _leaf("Quantity", type="integer", minimum=0, maximum=99),
                },
                "required": ["code"],
            },
        },
    },
    "required": [],
}
REGISTRY = facts.program_registry(SCHEMA, {})
CUSTOMER: dict[str, Any] = {
    "kind": "A",
    "note": "hello",
    "count": 5,
    "amount": "100.10",
    "amount_text": "100.10",
    "flag": True,
    "day": "2027-01-15",
    "at": "2027-01-15T10:00:00Z",
    "tags": ["X", "Y"],
    "items": [{"code": "R1", "qty": 2}, {"code": "R2", "qty": 5}],
}
LIVE = {"SURVEY_RULE", "SURVEY_OTHERWISE"}


def c(fact: str, op: str, value: Any = None, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"fact": f"input:/{fact}", "op": op, **extra}
    if value is not None:
        out["value"] = value
    return out


def rules(when: Any, on_unknown: str = "BLOCK") -> dict[str, Any]:
    return {
        "allowed_survey_codes": sorted(LIVE),
        "explicit_request": "DISABLED",
        "rules": [
            {
                "rule_id": "the-rule",
                "name": "The rule under test",
                "priority": 10,
                "enabled": True,
                "on_unknown": on_unknown,
                "when": when,
                "then": {"survey_code": "SURVEY_RULE"},
            }
        ],
        "default": {"action": "ASSIGN", "survey_code": "SURVEY_OTHERWISE"},
    }


def decide(when: Any, customer: dict[str, Any], on_unknown: str = "BLOCK") -> engine.Trace:
    inputs = facts.lookup_in(customer, {"case:market_code": "SG", "case:is_synthetic": True})
    return engine.evaluate(
        rule_document=rules(when, on_unknown),
        registry=REGISTRY,
        lookup=facts.with_derived(inputs, []),
        derived=[],
        requested_survey_code=None,
        targets=lambda code: engine.Target("AVAILABLE") if code in LIVE else engine.NOT_LIVE,
    )


def check(when: Any) -> list[lint.Finding]:
    return lint.validate_rule_set(
        lint.RuleSetInput(
            rule_document=rules(when),
            rule_schema_version=2,
            executable_survey_codes=frozenset(LIVE),
            specs_path=str(SPECS),
            input_schema=SCHEMA,
            program_document={},
            test_scenarios=[],
        )
    )


def defects(when: Any) -> set[tuple[str, str]]:
    return {(f.code, f.severity) for f in check(when) if f.code in ("ASN-001", "ASN-003")}


ITEM_QTY_5 = {"fact": "item:qty", "op": "gte", "value": 5}
ITEM_QTY_9 = {"fact": "item:qty", "op": "gt", "value": 9}
ITEM_HAS_CODE = {"fact": "item:code", "op": "ne", "value": "NONE"}
ITEM_IS_R1 = {"fact": "item:code", "op": "eq", "value": "R1"}
# (condition that is true for CUSTOMER, the same operator with a value that makes it false)
MATRIX: list[tuple[dict[str, Any], dict[str, Any]]] = [
    # choice (string with allowed values)
    (c("kind", "eq", "A"), c("kind", "eq", "B")),
    (c("kind", "ne", "B"), c("kind", "ne", "A")),
    (c("kind", "in", ["A", "C"]), c("kind", "in", ["B"])),
    (c("kind", "not_in", ["B"]), c("kind", "not_in", ["A"])),
    # free text: exact and case-sensitive
    (c("note", "eq", "hello"), c("note", "eq", "Hello")),
    (c("note", "ne", "Hello"), c("note", "ne", "hello")),
    (c("note", "in", ["hello", "x"]), c("note", "in", ["x"])),
    (c("note", "not_in", ["x"]), c("note", "not_in", ["hello"])),
    # whole number
    (c("count", "eq", 5), c("count", "eq", 6)),
    (c("count", "ne", 6), c("count", "ne", 5)),
    (c("count", "gt", 4), c("count", "gt", 5)),
    (c("count", "gte", 5), c("count", "gte", 6)),
    (c("count", "lt", 6), c("count", "lt", 5)),
    (c("count", "lte", 5), c("count", "lte", 4)),
    (c("count", "between", [5, 7]), c("count", "between", [6, 7])),
    (c("count", "in", [1, 5]), c("count", "in", [1, 2])),
    # decimal number
    (c("amount", "eq", "100.1"), c("amount", "eq", "100.11")),
    (c("amount", "ne", "100.11"), c("amount", "ne", "100.10")),
    (c("amount", "gt", "100.09"), c("amount", "gt", "100.10")),
    (c("amount", "gte", "100.10"), c("amount", "gte", "100.11")),
    (c("amount", "lt", "100.11"), c("amount", "lt", "100.10")),
    (c("amount", "lte", "100.10"), c("amount", "lte", "100.09")),
    (c("amount", "between", ["100", "100.10"]), c("amount", "between", ["100.11", "200"])),
    (c("amount", "in", ["100.10", "7"]), c("amount", "in", ["7"])),
    # yes / no
    (c("flag", "is_true"), c("flag", "is_false")),
    # date and date-time (fixed values only)
    (c("day", "before", "2027-02-01"), c("day", "before", "2027-01-15")),
    (c("day", "after", "2027-01-01"), c("day", "after", "2027-01-15")),
    (c("day", "on_or_before", "2027-01-15"), c("day", "on_or_before", "2027-01-14")),
    (c("day", "on_or_after", "2027-01-15"), c("day", "on_or_after", "2027-01-16")),
    (
        c("day", "between", ["2027-01-01", "2027-01-31"]),
        c("day", "between", ["2027-02-01", "2027-02-28"]),
    ),
    (c("at", "before", "2027-01-15T11:00:00Z"), c("at", "before", "2027-01-15T09:00:00Z")),
    (c("at", "after", "2027-01-15T09:00:00Z"), c("at", "after", "2027-01-15T11:00:00Z")),
    (
        c("at", "on_or_before", "2027-01-15T10:00:00Z"),
        c("at", "on_or_before", "2027-01-15T09:59:59Z"),
    ),
    (
        c("at", "on_or_after", "2027-01-15T10:00:00Z"),
        c("at", "on_or_after", "2027-01-15T10:00:01Z"),
    ),
    (
        c("at", "between", ["2027-01-15T00:00:00Z", "2027-01-16T00:00:00Z"]),
        c("at", "between", ["2027-01-16T00:00:00Z", "2027-01-17T00:00:00Z"]),
    ),
    # list of choices
    (c("tags", "contains", "X"), c("tags", "contains", "Z")),
    (c("tags", "contains_any", ["Z", "Y"]), c("tags", "contains_any", ["Z"])),
    (c("tags", "contains_all", ["X", "Y"]), c("tags", "contains_all", ["X", "Z"])),
    (c("tags", "count_gte", 2), c("tags", "count_gte", 3)),
    (c("tags", "count_lte", 2), c("tags", "count_lte", 1)),
    # repeating group
    (c("items", "any_item", where=ITEM_QTY_5), c("items", "any_item", where=ITEM_QTY_9)),
    (c("items", "all_items", where=ITEM_HAS_CODE), c("items", "all_items", where=ITEM_IS_R1)),
    (c("items", "count_gte", 2), c("items", "count_gte", 3)),
    (c("items", "count_lte", 2), c("items", "count_lte", 1)),
]


def _id(pair: tuple[dict[str, Any], dict[str, Any]]) -> str:
    return f"{pair[0]['fact'].removeprefix('input:/')}-{pair[0]['op']}"


@pytest.mark.parametrize("pair", MATRIX, ids=_id)
def test_every_operator_decides_a_rule_true_false_and_absent(
    pair: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    holds, fails = pair
    fact = str(holds["fact"])
    for condition in pair:
        assert defects(condition) == set(), condition  # valid for the field's type
    # True: the rule applies and its survey is selected.
    trace = decide(holds, CUSTOMER)
    assert trace.outcome["kind"] == engine.ASSIGNED
    assert (trace.outcome["survey_code"], trace.outcome["basis"]) == ("SURVEY_RULE", "RULE_MATCH")
    assert trace.rules[0]["result"] == "MATCHED"
    # False: the rule does not apply; "Otherwise" decides.
    trace = decide(fails, CUSTOMER)
    assert (trace.outcome["survey_code"], trace.outcome["basis"]) == (
        "SURVEY_OTHERWISE",
        "DEFAULT_SURVEY",
    )
    assert trace.rules[0]["result"] == "NOT_MATCHED"
    # Absent: never guessed. The case waits, naming the field; or the rule is skipped if the
    # author chose that.
    without = {k: v for k, v in CUSTOMER.items() if f"input:/{k}" != fact}
    trace = decide(holds, without)
    assert trace.outcome["kind"] == engine.PENDING
    assert trace.outcome["pending_reason"] == "RULE_INPUT_UNKNOWN"
    assert trace.rules[0]["result"] == "UNKNOWN_BLOCKED"
    assert trace.missing_fields == [fact]
    trace = decide(holds, without, "SKIP")
    assert trace.rules[0]["result"] == "UNKNOWN_SKIPPED"
    assert trace.outcome["basis"] == "DEFAULT_SURVEY"
    # Stored forms never carry the customer's value.
    stored = str(engine.summary(trace)) + str(engine.detail(trace))
    assert "actual_value" not in stored


def test_presence_emptiness_and_combinations_at_rule_level() -> None:
    # Presence tests are always definite, also for a field that was not sent.
    without_note = {k: v for k, v in CUSTOMER.items() if k != "note"}
    for condition, customer, result in (
        (c("note", "is_present"), CUSTOMER, "MATCHED"),
        (c("note", "is_present"), without_note, "NOT_MATCHED"),
        (c("note", "is_absent"), without_note, "MATCHED"),
        (c("note", "is_absent"), CUSTOMER, "NOT_MATCHED"),
        (c("tags", "is_empty"), {**CUSTOMER, "tags": []}, "MATCHED"),
        (c("tags", "is_empty"), CUSTOMER, "NOT_MATCHED"),
        (c("items", "is_empty"), {**CUSTOMER, "items": []}, "MATCHED"),
        (c("items", "is_empty"), CUSTOMER, "NOT_MATCHED"),
    ):
        assert defects(condition) == set(), condition
        assert decide(condition, customer).rules[0]["result"] == result, condition
    # An empty list is a value; a list that was not sent is not.
    no_tags = {k: v for k, v in CUSTOMER.items() if k != "tags"}
    assert decide(c("tags", "is_empty"), no_tags).rules[0]["result"] == "UNKNOWN_BLOCKED"
    # all / any / not over true, false and unknown (design section 6.2), through a rule.
    true, false, unknown = c("flag", "is_true"), c("flag", "is_false"), c("note", "eq", "x")
    expected = {
        ("all", "T", "T"): "MATCHED",
        ("all", "T", "F"): "NOT_MATCHED",
        ("all", "T", "U"): "UNKNOWN_BLOCKED",
        ("all", "F", "U"): "NOT_MATCHED",
        ("any", "T", "U"): "MATCHED",
        ("any", "F", "U"): "UNKNOWN_BLOCKED",
        ("any", "F", "F"): "NOT_MATCHED",
    }
    by = {"T": true, "F": false, "U": unknown}
    for (op, a, b), result in expected.items():
        for left, right in ((a, b), (b, a)):
            trace = decide({op: [by[left], by[right]]}, without_note)
            assert trace.rules[0]["result"] == result, (op, left, right)
    assert decide({"not": true}, CUSTOMER).rules[0]["result"] == "NOT_MATCHED"
    assert decide({"not": false}, CUSTOMER).rules[0]["result"] == "MATCHED"
    assert decide({"not": unknown}, without_note).rules[0]["result"] == "UNKNOWN_BLOCKED"
    guarded = {"any": [c("note", "is_absent"), c("note", "eq", "x")]}
    assert decide(guarded, without_note).rules[0]["result"] == "MATCHED"


def test_defects_in_a_rule_condition_are_reported() -> None:
    """AC-F005-004 defects: operator on the wrong type, a value outside the allowed values or
    bounds, a range written backwards, nesting deeper than 4 and more than 50 comparisons
    (ASN-003 each, as condition.v1 states); a shape the rule document does not allow (ASN-001)."""
    assert defects(c("kind", "gt", "A")) == {("ASN-003", "E")}
    assert defects(c("flag", "eq", "yes")) == {("ASN-003", "E")}
    assert defects(c("kind", "eq", "NOT_A_CHOICE")) == {("ASN-003", "E")}
    assert defects(c("count", "eq", 11)) == {("ASN-003", "E")}
    assert defects(c("count", "between", [7, 5])) == {("ASN-003", "E")}
    assert defects(c("amount", "between", ["200", "100"])) == {("ASN-003", "E")}
    assert defects(c("nothing_here", "eq", "x")) == {("ASN-003", "E")}
    # Nesting: a single comparison has depth 1; depth 4 is the limit, depth 5 is refused.
    deep: Any = c("flag", "is_true")
    for _ in range(3):
        deep = {"all": [deep]}
    assert defects(deep) == set()
    too_deep = [f for f in check({"any": [deep]}) if f.code == "ASN-003"]
    assert [(f.severity, f.params["reason"]) for f in too_deep] == [("E", "too_deep")]
    # Size: 50 comparisons are the limit, 51 are refused.
    groups = [{"any": [c("count", "eq", n) for n in range(10)]} for _ in range(5)]
    assert defects({"all": groups}) == set()
    too_many = [f for f in check({"all": [*groups, c("flag", "is_true")]}) if f.code == "ASN-003"]
    assert [(f.severity, f.params["reason"]) for f in too_many] == [("E", "too_many_conditions")]
    # A shape the rule document does not allow at all (21 entries in one group).
    crowded = {"all": [c("count", "eq", n % 10) for n in range(21)]}
    assert defects(crowded) == {("ASN-001", "E")}


@pytest.mark.parametrize(
    ("sent", "op", "configured", "applies"),
    [
        ("10.10", "eq", "10.1", True),
        ("9.99", "lt", "10", True),
        ("10000.01", "gt", "10000", True),
        ("10000.00", "gt", "10000", False),
        ("0.10", "eq", "0.1", True),
        ("0.30", "eq", "0.3", True),  # 0.1 + 0.2 territory: exact, never binary floating point
        # Twenty significant digits: beyond what floating point can tell apart.
        ("12345678901234567890.01", "gt", "12345678901234567890.00", True),
        ("12345678901234567890.01", "eq", "12345678901234567890.02", False),
        (
            "123456789012345678.25",
            "between",
            ["123456789012345678.24", "123456789012345678.26"],
            True,
        ),
    ],
)
def test_decimal_fields_compare_exactly_through_a_rule(
    sent: str, op: str, configured: Any, applies: bool
) -> None:
    """AC-F005-005: the field marked as a decimal number compares by exact decimal arithmetic."""
    condition = c("amount", op, configured)
    assert defects(condition) == set()
    trace = decide(condition, {**CUSTOMER, "amount": sent})
    assert (trace.rules[0]["result"] == "MATCHED") is applies
    assert trace.outcome["survey_code"] == ("SURVEY_RULE" if applies else "SURVEY_OTHERWISE")


def test_an_unmarked_text_field_accepts_only_text_comparisons() -> None:
    """AC-F005-005: the identical field without the decimal marker is text."""
    for op, value in (
        ("gt", "10"),
        ("gte", "10"),
        ("lt", "10"),
        ("lte", "10"),
        ("between", ["1", "2"]),
    ):
        assert defects(c("amount_text", op, value)) == {("ASN-003", "E")}, op
    assert defects(c("amount_text", "eq", "100.10")) == set()
    # As text, "100.1" and "100.10" are different values.
    assert decide(c("amount_text", "eq", "100.10"), CUSTOMER).rules[0]["result"] == "MATCHED"
    assert decide(c("amount_text", "eq", "100.1"), CUSTOMER).rules[0]["result"] == "NOT_MATCHED"

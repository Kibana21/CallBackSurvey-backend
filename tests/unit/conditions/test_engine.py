"""Covers AC-F004-021 (three-valued evaluation, every operator), AC-F004-018 (type checking,
depth and size limits), AC-F004-006 and AC-F004-068 (calculated fields: decision tables and
their data protection label) / TC ids as the criteria. Pure functions, no database."""

from __future__ import annotations

from typing import Any

import pytest

from callbacksurvey.modules.conditions import engine
from callbacksurvey.modules.conditions.engine import ABSENT, FALSE, TRUE, UNKNOWN, FactType
from callbacksurvey.modules.configuration import facts
from callbacksurvey.modules.configuration import validation as lint
from tests.support.cp02 import SPECS, schema

T = FactType
REG: dict[str, FactType] = {
    "input:/kind": T("enum", enum=("A", "B", "C"), optional=False),
    "input:/note": T("string"),
    "input:/count": T("integer", minimum=0, maximum=10),
    "input:/amount": T("decimal"),
    "input:/flag": T("boolean"),
    "input:/day": T("date"),
    "input:/at": T("date-time"),
    "input:/tags": T("array", item=T("enum", enum=("X", "Y", "Z"), optional=False)),
    "input:/items": T(
        "object_array", fields={"code": T("string"), "qty": T("integer")}, optional=False
    ),
}
VALUES: dict[str, Any] = {
    "input:/kind": "A",
    "input:/count": 5,
    "input:/amount": "100.10",
    "input:/flag": True,
    "input:/day": "2027-01-15",
    "input:/at": "2027-01-15T10:00:00Z",
    "input:/tags": ["X", "Y"],
    "input:/items": [{"code": "R1", "qty": 2}, {"code": "R2", "qty": 5}],
}


def ev(condition: Any, values: dict[str, Any] | None = None) -> str:
    data = VALUES if values is None else values
    return engine.evaluate(condition, REG, lambda f: data.get(f, ABSENT))


def leaf(fact: str, op: str, value: Any = None, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"fact": f"input:/{fact}", "op": op, **extra}
    if value is not None:
        out["value"] = value
    return out


def test_truth_tables_are_three_valued() -> None:
    t, f, u = leaf("flag", "is_true"), leaf("flag", "is_false"), leaf("note", "eq", "x")
    assert (ev(t), ev(f), ev(u)) == (TRUE, FALSE, UNKNOWN)
    table = {
        ("all", TRUE, TRUE): TRUE,
        ("all", TRUE, FALSE): FALSE,
        ("all", TRUE, UNKNOWN): UNKNOWN,
        ("all", FALSE, UNKNOWN): FALSE,
        ("all", UNKNOWN, UNKNOWN): UNKNOWN,
        ("all", FALSE, FALSE): FALSE,
        ("any", TRUE, UNKNOWN): TRUE,
        ("any", FALSE, UNKNOWN): UNKNOWN,
        ("any", FALSE, FALSE): FALSE,
        ("any", TRUE, FALSE): TRUE,
        ("any", TRUE, TRUE): TRUE,
        ("any", UNKNOWN, UNKNOWN): UNKNOWN,
    }
    by_result = {TRUE: t, FALSE: f, UNKNOWN: u}
    for (op, a, b), expected in table.items():
        assert ev({op: [by_result[a], by_result[b]]}) == expected, (op, a, b)
        assert ev({op: [by_result[b], by_result[a]]}) == expected, (op, b, a)
    assert [ev({"not": c}) for c in (t, f, u)] == [FALSE, TRUE, UNKNOWN]
    assert ev({"always": True}) == TRUE


def test_presence_is_always_definite() -> None:
    assert ev(leaf("note", "is_present")) == FALSE
    assert ev(leaf("note", "is_absent")) == TRUE
    assert ev(leaf("kind", "is_present")) == TRUE
    assert ev(leaf("kind", "is_absent")) == FALSE
    assert ev(leaf("kind", "eq", "A"), {}) == UNKNOWN  # no value: never guessed


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        (leaf("kind", "eq", "A"), TRUE),
        (leaf("kind", "eq", "B"), FALSE),
        (leaf("kind", "ne", "B"), TRUE),
        (leaf("kind", "ne", "A"), FALSE),
        (leaf("kind", "in", ["A", "C"]), TRUE),
        (leaf("kind", "in", ["B"]), FALSE),
        (leaf("kind", "not_in", ["B"]), TRUE),
        (leaf("kind", "not_in", ["A"]), FALSE),
        (leaf("count", "eq", 5), TRUE),
        (leaf("count", "ne", 5), FALSE),
        (leaf("count", "gt", 4), TRUE),
        (leaf("count", "gt", 5), FALSE),
        (leaf("count", "gte", 5), TRUE),
        (leaf("count", "gte", 6), FALSE),
        (leaf("count", "lt", 6), TRUE),
        (leaf("count", "lt", 5), FALSE),
        (leaf("count", "lte", 5), TRUE),
        (leaf("count", "lte", 4), FALSE),
        (leaf("count", "between", [5, 7]), TRUE),
        (leaf("count", "between", [6, 7]), FALSE),
        (leaf("count", "in", [1, 5]), TRUE),
        (leaf("count", "in", [1, 2]), FALSE),
        # Decimals are compared exactly, never as floating point.
        (leaf("amount", "eq", "100.1"), TRUE),
        (leaf("amount", "gt", "100.09"), TRUE),
        (leaf("amount", "gt", "100.10"), FALSE),
        (leaf("amount", "gte", "50000"), FALSE),
        (leaf("amount", "between", ["100", "100.10"]), TRUE),
        (leaf("amount", "lt", 100), FALSE),
        (leaf("flag", "is_true"), TRUE),
        (leaf("flag", "is_false"), FALSE),
        (leaf("day", "before", "2027-02-01"), TRUE),
        (leaf("day", "before", "2027-01-15"), FALSE),
        (leaf("day", "after", "2027-01-01"), TRUE),
        (leaf("day", "after", "2027-01-15"), FALSE),
        (leaf("day", "on_or_before", "2027-01-15"), TRUE),
        (leaf("day", "on_or_before", "2027-01-14"), FALSE),
        (leaf("day", "on_or_after", "2027-01-15"), TRUE),
        (leaf("day", "on_or_after", "2027-01-16"), FALSE),
        (leaf("day", "between", ["2027-01-01", "2027-01-31"]), TRUE),
        (leaf("day", "between", ["2027-02-01", "2027-02-28"]), FALSE),
        (leaf("at", "after", "2027-01-15T09:00:00Z"), TRUE),
        (leaf("at", "before", "2027-01-15T09:00:00Z"), FALSE),
        (leaf("tags", "contains", "X"), TRUE),
        (leaf("tags", "contains", "Z"), FALSE),
        (leaf("tags", "contains_any", ["Z", "Y"]), TRUE),
        (leaf("tags", "contains_any", ["Z"]), FALSE),
        (leaf("tags", "contains_all", ["X", "Y"]), TRUE),
        (leaf("tags", "contains_all", ["X", "Z"]), FALSE),
        (leaf("tags", "is_empty"), FALSE),
        (leaf("tags", "count_gte", 2), TRUE),
        (leaf("tags", "count_gte", 3), FALSE),
        (leaf("tags", "count_lte", 2), TRUE),
        (leaf("tags", "count_lte", 1), FALSE),
        (leaf("items", "count_gte", 2), TRUE),
        (leaf("items", "is_empty"), FALSE),
        (leaf("items", "any_item", where={"fact": "item:qty", "op": "gte", "value": 5}), TRUE),
        (leaf("items", "any_item", where={"fact": "item:qty", "op": "gt", "value": 5}), FALSE),
        (leaf("items", "all_items", where={"fact": "item:qty", "op": "gte", "value": 2}), TRUE),
        (leaf("items", "all_items", where={"fact": "item:code", "op": "eq", "value": "R1"}), FALSE),
    ],
)
def test_every_operator_has_a_true_and_a_false_case(condition: Any, expected: str) -> None:
    assert engine.check(condition, REG) == []
    assert ev(condition) == expected


def test_empty_list_is_empty() -> None:
    assert ev(leaf("tags", "is_empty"), {"input:/tags": []}) == TRUE


def test_operators_and_values_are_type_checked() -> None:
    def reasons(condition: Any) -> list[str]:
        return [p.reason for p in engine.check(condition, REG)]

    assert reasons(leaf("nothing", "eq", "x")) == ["unknown_fact"]
    assert reasons({"fact": "answer:greeting_done", "op": "is_true"}) == ["unknown_fact"]
    assert reasons(leaf("kind", "gt", "A")) == ["invalid_operator"]
    assert reasons(leaf("count", "is_true")) == ["invalid_operator"]
    assert reasons(leaf("flag", "eq", "yes")) == ["invalid_operator"]
    assert reasons(leaf("kind", "eq", "Z")) == ["invalid_value"]  # not one of the choices
    assert reasons(leaf("kind", "in", ["A", "Z"])) == ["invalid_value"]
    assert reasons(leaf("count", "eq", 11)) == ["invalid_value"]  # outside the bounds
    assert reasons(leaf("count", "eq", "5")) == ["invalid_value"]
    assert reasons(leaf("count", "between", [7, 5])) == ["invalid_value"]
    assert reasons(leaf("amount", "gte", "a lot")) == ["invalid_value"]
    assert reasons(leaf("day", "before", "15/01/2027")) == ["invalid_value"]
    assert reasons(leaf("tags", "contains", "Q")) == ["invalid_value"]
    assert reasons(leaf("tags", "count_gte", -1)) == ["invalid_value"]
    assert reasons(
        leaf("items", "any_item", where={"fact": "item:ghost", "op": "eq", "value": "x"})
    ) == ["unknown_fact"]
    assert reasons(leaf("note", "is_present")) == []  # presence works for every type


def test_depth_and_size_limits() -> None:
    a = leaf("flag", "is_true")
    depth4 = {"all": [{"any": [{"not": a}, a]}, a]}
    assert engine.size(depth4)[0] == 4
    assert engine.check(depth4, REG) == []
    depth5 = {"all": [{"any": [{"not": {"all": [a]}}]}]}
    assert [p.reason for p in engine.check(depth5, REG)] == ["too_deep"]
    many = {"any": [{"all": [a] * 20}, {"all": [a] * 20}, {"all": [a] * 11}]}
    assert engine.size(many)[1] == 51
    assert [p.reason for p in engine.check(many, REG)] == ["too_many_conditions"]


def test_unguarded_optional_input_is_reported_and_a_guard_removes_it() -> None:
    bare = leaf("note", "eq", "x")
    assert [leaf_.pointer for leaf_ in engine.may_be_unknown(bare, REG)] == [""]
    guarded = {"all": [leaf("note", "is_present"), bare]}
    assert engine.may_be_unknown(guarded, REG) == []
    assert engine.may_be_unknown(leaf("kind", "eq", "A"), REG) == []  # required: never missing


def test_what_a_condition_implies() -> None:
    cond = {
        "all": [
            {"fact": "answer:a", "op": "is_false"},
            {"fact": "answer:b", "op": "eq", "value": "NO"},
            {"fact": "answer:c", "op": "in", "value": ["ONLY"]},
            {"any": [{"fact": "answer:d", "op": "is_true"}]},
        ]
    }
    assert engine.implied_values(cond) == {"answer:a": False, "answer:b": "NO", "answer:c": "ONLY"}


# --- calculated fields (AC-F004-006, -068) --------------------------------------------------

V2 = schema("POST_SALE_VERIFICATION.v2")
RISK: dict[str, Any] = {
    "name": "risk_tier",
    "title": "Risk tier",
    "values": ["STANDARD", "ELEVATED", "HIGH"],
    "x-classification": "CONFIDENTIAL",
    "rows": [
        {
            "when": {
                "all": [
                    {"fact": "input:/selected_client", "op": "is_true"},
                    {"fact": "input:/policy/is_replacement", "op": "is_true"},
                ]
            },
            "value": "HIGH",
        },
        {
            "when": {
                "any": [
                    {"fact": "input:/selected_client", "op": "is_true"},
                    {"fact": "input:/policy/is_replacement", "op": "is_true"},
                    {"fact": "input:/policy/product_type", "op": "in", "value": ["ILP"]},
                ]
            },
            "value": "ELEVATED",
        },
    ],
    "default": "STANDARD",
}


def derived(selected: bool | None, replacement: bool | None, product: str | None) -> str:
    variables: dict[str, Any] = {"policy": {}}
    if selected is not None:
        variables["selected_client"] = selected
    if replacement is not None:
        variables["policy"]["is_replacement"] = replacement
    if product is not None:
        variables["policy"]["product_type"] = product
    registry = facts.program_registry(V2, {"derived_facts": [RISK]})
    out = facts.evaluate_derived({"derived_facts": [RISK]}, registry, facts.lookup_in(variables))
    return out["risk_tier"]


@pytest.mark.parametrize(
    ("selected", "replacement", "product", "expected"),
    [
        (True, True, "PAR", "HIGH"),  # first matching row wins
        (True, True, "ILP", "HIGH"),
        (True, False, "PAR", "ELEVATED"),
        (False, True, "PAR", "ELEVATED"),
        (False, False, "ILP", "ELEVATED"),
        (False, False, "PAR", "STANDARD"),  # no row matches: the default
        (False, False, "IP", "STANDARD"),
        (False, False, "WHOLE_LIFE", "STANDARD"),
        (True, False, "ILP", "ELEVATED"),
        (False, True, "ILP", "ELEVATED"),
        (None, None, "ILP", "ELEVATED"),  # unknown rows are skipped, a later row still decides
        (None, None, None, "STANDARD"),
    ],
)
def test_calculated_field_decision_table(
    selected: bool | None, replacement: bool | None, product: str | None, expected: str
) -> None:
    assert derived(selected, replacement, product) == expected


def program_findings(fact: dict[str, Any], *more: dict[str, Any]) -> set[tuple[str, str]]:
    found = lint.validate_program(
        input_schema=V2,
        program_document={"derived_facts": [fact, *more]},
        test_only=True,
        published_schema=None,
        specs_path=str(SPECS),
    )
    return {(f.code, f.pointer) for f in found if f.severity == "E"}


def test_calculated_field_defects_and_data_protection_label() -> None:
    assert program_findings(RISK) == set()
    assert ("PRG-006", "/derived_facts/1/name") in program_findings(RISK, RISK)  # duplicate name
    bad_value = {**RISK, "rows": [{**RISK["rows"][0], "value": "EXTREME"}]}
    assert ("PRG-006", "/derived_facts/0/rows/0/value") in program_findings(bad_value)
    no_default = {k: v for k, v in RISK.items() if k != "default"}
    assert any(code == "PRG-006" for code, _p in program_findings(no_default))
    bad_operator = {
        **RISK,
        "rows": [
            {
                "when": {"fact": "input:/policy/product_type", "op": "gt", "value": "ILP"},
                "value": "HIGH",
            }
        ],
    }
    assert ("PRG-006", "/derived_facts/0/rows/0/when/op") in program_findings(bad_operator)
    chained = {
        **RISK,
        "name": "second",
        "rows": [
            {"when": {"fact": "derived:risk_tier", "op": "eq", "value": "HIGH"}, "value": "HIGH"}
        ],
    }
    assert ("PRG-006", "/derived_facts/1/rows/0/when") in program_findings(RISK, chained)
    # The label must be at least the highest label of the fields read (never assumed Internal).
    missing = {k: v for k, v in RISK.items() if k != "x-classification"}
    assert any(code in ("PRG-011", "PRG-006") for code, _p in program_findings(missing))
    assert ("PRG-011", "/derived_facts/0/x-classification") in program_findings(
        {**RISK, "x-classification": "INTERNAL"}
    )
    internal_only = {
        **RISK,
        "x-classification": "INTERNAL",
        "rows": [{"when": {"fact": "case:is_synthetic", "op": "is_true"}, "value": "HIGH"}],
    }
    assert program_findings(internal_only) == set()

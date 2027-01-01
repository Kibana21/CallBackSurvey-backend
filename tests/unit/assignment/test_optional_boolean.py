"""Covers AC-F005-051 (unit level, CP-03 final closure): an optional Yes/No value inside a
repeating group is Yes, No or not provided. Not provided is accepted by validation, stays
missing, evaluates UNKNOWN (never as No) in a condition, and a rule that needs it waits or is
skipped as the rule says. Pure functions over an in-test synthetic schema; no database and no
fixture is changed."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from callbacksurvey.modules.assignment import engine as assignment
from callbacksurvey.modules.conditions import engine
from callbacksurvey.modules.conditions.engine import FALSE, TRUE, UNKNOWN
from callbacksurvey.modules.configuration import facts
from callbacksurvey.modules.configuration import schema as schemas
from tests.support.cp02 import SPECS
from tests.support.m2 import example

BASE = example("POST_SALE_VERIFICATION.v3.input.schema.example.json")
DOCUMENT = example("program-document.POST_SALE_VERIFICATION.json")
RULES = example("rules.POST_SALE_VERIFICATION.v2.json")
FACT = "input:/policy/riders"


def _schema() -> dict[str, Any]:
    out: dict[str, Any] = copy.deepcopy(BASE)
    rider = out["properties"]["policy"]["properties"]["riders"]["items"]
    rider["properties"]["waiver_included"] = {
        "type": "boolean",
        "title": "Waiver included",
        "x-classification": "INTERNAL",
    }
    return out  # not in `required`: the value is optional


SCHEMA = _schema()
REGISTRY = facts.program_registry(SCHEMA, DOCUMENT)


def _customer(*riders: dict[str, Any]) -> dict[str, Any]:
    return {
        "customer": {"name": "Synthetic Test Customer"},
        "policy": {
            "policy_reference": "SYN-POL-0001",
            "product_type": "PAR",
            "sales_channel": "F2F",
            "premium": {"amount": "800.00", "currency": "SGD", "payment_frequency": "MONTHLY"},
            "purchase_date": "2026-12-01",
            "is_replacement": False,
            "riders": list(riders),
        },
        "selected_client": False,
    }


YES = {"rider_code": "CI_RIDER", "waiver_included": True}
NO = {"rider_code": "CI_RIDER", "waiver_included": False}
MISSING = {"rider_code": "CI_RIDER"}


def _where(op: str) -> dict[str, Any]:
    return {"fact": FACT, "op": "any_item", "where": {"fact": "item:waiver_included", "op": op}}


def _evaluate(condition: dict[str, Any], *riders: dict[str, Any]) -> str:
    return engine.evaluate(condition, REGISTRY, facts.lookup_in(_customer(*riders)))


def test_the_approved_schema_model_allows_it_and_the_field_is_known_as_optional() -> None:
    schemas.validate_program_schema(SCHEMA, str(SPECS))
    field = REGISTRY[FACT].fields["waiver_included"]
    assert (field.kind, field.optional) == ("boolean", True)
    for op in ("is_true", "is_false", "is_present", "is_absent"):
        assert engine.check(_where(op), REGISTRY) == []


def test_validation_accepts_yes_no_and_not_provided_and_nothing_else() -> None:
    for rider in (YES, NO, MISSING):
        variables = _customer(rider)
        before = copy.deepcopy(variables)
        assert schemas.validate_variables(SCHEMA, variables) == []
        assert variables == before  # validation adds no default: missing stays missing
    assert "waiver_included" not in _customer(MISSING)["policy"]["riders"][0]
    for wrong in ("no", 0, None):
        errors = schemas.validate_variables(
            SCHEMA, _customer({"rider_code": "CI_RIDER", "waiver_included": wrong})
        )
        assert [e["pointer"] for e in errors] == ["/variables/policy/riders/0/waiver_included"]


@pytest.mark.parametrize(
    ("op", "rider", "expected"),
    [
        ("is_true", YES, TRUE),
        ("is_true", NO, FALSE),
        ("is_true", MISSING, UNKNOWN),
        ("is_false", YES, FALSE),
        ("is_false", NO, TRUE),
        ("is_false", MISSING, UNKNOWN),  # not provided is not No
        ("is_present", MISSING, FALSE),
        ("is_present", NO, TRUE),
        ("is_absent", MISSING, TRUE),
        ("is_absent", NO, FALSE),
    ],
)
def test_a_condition_tells_the_three_states_apart(
    op: str, rider: dict[str, Any], expected: str
) -> None:
    assert _evaluate(_where(op), rider) == expected


def test_one_known_answer_among_several_entries_decides_where_it_can() -> None:
    assert _evaluate(_where("is_false"), MISSING, NO) == TRUE
    assert _evaluate(_where("is_false"), MISSING, YES) == UNKNOWN
    assert _evaluate(_where("is_false"), YES, YES) == FALSE
    assert _evaluate(_where("is_false")) == FALSE  # an empty list has no such entry


def _select(rider: dict[str, Any], on_unknown: str) -> dict[str, Any]:
    rules: dict[str, Any] = copy.deepcopy(RULES)
    rules["rules"] = [
        {
            "rule_id": "no-waiver",
            "name": "A rider without waiver",
            "priority": 10,
            "enabled": True,
            "on_unknown": on_unknown,
            "when": _where("is_false"),
            "then": {"survey_code": "PSV_ENHANCED"},
        }
    ]
    inputs = facts.lookup_in(
        _customer(rider), {"case:market_code": "SG", "case:is_synthetic": True}
    )
    derived = facts.evaluate_derived_detail(DOCUMENT, REGISTRY, inputs)
    trace = assignment.evaluate(
        rule_document=rules,
        registry=REGISTRY,
        lookup=facts.with_derived(inputs, derived),
        derived=derived,
        requested_survey_code=None,
        targets=lambda _code: assignment.Target("AVAILABLE"),
        simulate=True,
    )
    return {**trace.outcome, "missing": trace.missing_fields}


def test_survey_selection_never_treats_not_provided_as_no() -> None:
    assert _select(NO, "BLOCK")["survey_code"] == "PSV_ENHANCED"
    assert _select(YES, "BLOCK")["survey_code"] == "PSV_GENERAL"  # the default survey
    waiting = _select(MISSING, "BLOCK")
    assert (waiting["kind"], waiting["pending_reason"]) == ("PENDING", "RULE_INPUT_UNKNOWN")
    assert waiting["missing"] == [FACT]
    skipped = _select(MISSING, "SKIP")
    assert (skipped["basis"], skipped["survey_code"]) == ("DEFAULT_SURVEY", "PSV_GENERAL")

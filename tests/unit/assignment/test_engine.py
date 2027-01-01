"""Covers (unit level) AC-F005-004 (rule side), -006, -007, -008, -009, -010, -013, -040 and
the survey selection engine's determinism. No database: pure functions over example documents."""

from __future__ import annotations

import copy
import json
import random
from typing import Any

from callbacksurvey.modules.assignment import engine
from callbacksurvey.modules.conditions import overlap
from callbacksurvey.modules.conditions.engine import ABSENT
from callbacksurvey.modules.configuration import facts
from callbacksurvey.modules.configuration import validation as lint
from tests.support.cp02 import SPECS, schema
from tests.support.m2 import example

SCHEMA = example("POST_SALE_VERIFICATION.v3.input.schema.example.json")
DOCUMENT = example("program-document.POST_SALE_VERIFICATION.json")
RULES = example("rules.POST_SALE_VERIFICATION.v2.json")
SCENARIOS = json.loads(
    (SPECS / "04-contracts/examples/cp03/scenarios.POST_SALE_VERIFICATION.json").read_text()
)
REGISTRY = facts.program_registry(SCHEMA, DOCUMENT)
LIVE = {"PSV_GENERAL", "PSV_ILP_NFTF", "PSV_ENHANCED", "PSV_DETAILED"}


def targets(code: str) -> engine.Target:
    return engine.Target("AVAILABLE") if code in LIVE else engine.NOT_LIVE


def run(
    variables: dict[str, Any],
    rules: dict[str, Any] = RULES,
    *,
    requested: str | None = None,
    simulate: bool = False,
    available: Any = targets,
) -> engine.Trace:
    inputs = facts.lookup_in(variables, {"case:market_code": "SG", "case:is_synthetic": True})
    derived = facts.evaluate_derived_detail(DOCUMENT, REGISTRY, inputs)
    return engine.evaluate(
        rule_document=rules,
        registry=REGISTRY,
        lookup=facts.with_derived(inputs, derived),
        derived=derived,
        requested_survey_code=requested,
        targets=available,
        simulate=simulate,
    )


def customer(scenario_id: str) -> dict[str, Any]:
    found = next(s for s in SCENARIOS if s["scenario_id"] == scenario_id)
    out: dict[str, Any] = copy.deepcopy(found["variables"])
    return out


def test_every_saved_scenario_gives_its_expected_result() -> None:
    for scenario in SCENARIOS:
        trace = run(scenario["variables"])
        assert engine.actual_of(trace) == scenario["expected"], scenario["scenario_id"]


def test_the_result_is_deterministic_whatever_order_rules_are_stored_in() -> None:
    """AC-F005-006: 100 evaluations and shuffled storage order give one identical trace."""
    variables = customer("remote-ilp-high-risk")
    first = run(variables)
    assert first.winner == "ilp-nftf"
    assert [r["priority"] for r in first.rules] == [10, 20, 30, 40]
    assert [r["result"] for r in first.rules] == ["MATCHED", *["NOT_EVALUATED"] * 3]
    shuffler = random.Random(7)
    for _ in range(100):
        shuffled = copy.deepcopy(RULES)
        shuffler.shuffle(shuffled["rules"])
        again = run(variables, shuffled)
        assert (again.rules, again.outcome, again.derived_facts) == (
            first.rules,
            first.outcome,
            first.derived_facts,
        )


def test_a_disabled_rule_is_never_evaluated_and_the_next_one_decides() -> None:
    rules = copy.deepcopy(RULES)
    rules["rules"][0]["enabled"] = False
    trace = run(customer("remote-ilp-high-risk"), rules)
    assert trace.rules[0]["result"] == "DISABLED"
    assert trace.rules[0]["conditions"] == []
    assert trace.winner == "high-risk"
    assert trace.outcome["survey_code"] == "PSV_DETAILED"


def test_unknown_blocks_or_is_skipped_as_configured() -> None:
    """AC-F005-007: the platform never guesses that a higher-priority rule does not apply."""
    variables = customer("rider-without-cover")
    skipped = run(variables)
    assert skipped.rules[3]["result"] == "UNKNOWN_SKIPPED"
    assert skipped.outcome["basis"] == "DEFAULT_SURVEY"
    blocking = copy.deepcopy(RULES)
    blocking["rules"][3]["on_unknown"] = "BLOCK"
    blocked = run(variables, blocking)
    assert blocked.outcome == {
        "kind": "PENDING",
        "basis": None,
        "survey_code": None,
        "survey_title": None,
        "survey_version_id": None,
        "survey_version_no": None,
        "pending_reason": "RULE_INPUT_UNKNOWN",
        "step": "RULES",
    }
    assert blocked.missing_fields == ["input:/policy/riders"]
    assert engine.actual_of(blocked)["rule_id"] is None  # no rule matched
    waiting = copy.deepcopy(RULES)
    waiting["default"] = {"action": "PENDING"}
    assert run(variables, waiting).outcome["pending_reason"] == "NO_RULE_MATCHED"


def test_target_check_and_version_1_documents_keep_cp02_behaviour() -> None:
    """AC-F005-008, -010: no live version, hold, unfit survey; version-1 rules as in CP-02."""
    ordinary = customer("ordinary-sale")
    for status, reason in (
        ("NOT_LIVE", "NO_ACTIVE_SURVEY_VERSION"),
        ("PLACEHOLDER", "NO_ACTIVE_SURVEY_VERSION"),  # version-2 rules need questions
        ("ON_HOLD", "SURVEY_VERSION_ON_HOLD"),
        ("INCOMPATIBLE", "SURVEY_INCOMPATIBLE_WITH_CASE_PROGRAM"),
    ):
        trace = run(ordinary, available=lambda _code, s=status: engine.Target(s))
        assert (trace.outcome["kind"], trace.outcome["pending_reason"]) == ("PENDING", reason)
        assert trace.outcome["step"] == "TARGET_CHECK"
    v1 = {"allowed_survey_codes": ["PSV_STANDARD"], "default_survey_code": "PSV_STANDARD"}
    placeholder = run(ordinary, v1, available=lambda _code: engine.Target("PLACEHOLDER"))
    assert placeholder.outcome["basis"] == "DEFAULT_SURVEY"  # CP-02: the placeholder is pinned
    named = run(
        ordinary, v1, requested="PSV_STANDARD", available=lambda _c: engine.Target("AVAILABLE")
    )
    assert named.outcome["basis"] == "REQUESTED_SURVEY"
    assert run(ordinary, v1, requested="OTHER").outcome["kind"] == "REQUEST_REJECTED"
    no_default = {"allowed_survey_codes": ["X_SURVEY"], "default_survey_code": None}
    assert run(ordinary, no_default).outcome["pending_reason"] == "NO_DEFAULT_SURVEY"
    assert run(ordinary, requested="PSV_GENERAL").outcome["kind"] == "REQUEST_REJECTED"  # off


def test_stored_forms_hold_no_customer_value() -> None:
    """AC-F005-017: only the simulator's trace carries the (synthetic) values."""
    variables = customer("high-risk")
    stored = run(variables)
    blob = json.dumps([engine.summary(stored), engine.detail(stored)])
    assert "actual_value" not in blob
    assert "60000.00" not in blob
    assert "Synthetic Test Customer" not in blob
    assert "HIGH" not in json.dumps(engine.summary(stored))  # calculated values: detail only
    assert engine.detail(stored)["derived_facts"][0]["value"] == "HIGH"
    simulated = run(variables, simulate=True)
    assert not any(r["result"] == "NOT_EVALUATED" for r in simulated.rules)
    assert simulated.rules[1]["conditions"][0]["actual_value"] == "HIGH"


def test_an_unresolved_calculated_field_has_no_value() -> None:
    """AC-F005-009: UNRESOLVED makes a comparison UNKNOWN; presence checks stay definite."""
    document = example("program-document.SERVICE_FOLLOW_UP.json")
    registry = facts.program_registry(schema("SERVICE_FOLLOW_UP.v1"), document)
    inputs = facts.lookup_in({"follow_up": {"topics": ["NEXT_STEPS"]}})
    derived = facts.evaluate_derived_detail(document, registry, inputs)
    assert derived[0]["value"] == "UNRESOLVED"
    assert derived[0]["matched_row"] is None
    lookup = facts.with_derived(inputs, derived)
    assert lookup("derived:follow_up_priority") is ABSENT
    scored = facts.lookup_in({"follow_up": {"topics": [], "previous_score": 2}})
    assert facts.evaluate_derived_detail(document, registry, scored)[0] == {
        "name": "follow_up_priority",
        "title": "Follow-up priority",
        "classification": "CONFIDENTIAL",
        "value": "PRIORITY",
        "matched_row": 0,
    }


def test_overlap_analysis_is_exact_for_simple_conditions_and_cautious_otherwise() -> None:
    """AC-F005-013 (a): exact for choice, yes/no and whole-number customer fields."""
    ilp = {"fact": "input:/policy/product_type", "op": "eq", "value": "ILP"}
    par = {"fact": "input:/policy/product_type", "op": "in", "value": ["PAR", "IP"]}
    nftf = {"fact": "input:/policy/sales_channel", "op": "eq", "value": "NFTF"}
    replaced = {"fact": "input:/policy/is_replacement", "op": "is_true"}
    not_replaced = {"fact": "input:/policy/is_replacement", "op": "is_false"}
    long_term = {"fact": "input:/policy/policy_term_years", "op": "gte", "value": 20}
    short_term = {"fact": "input:/policy/policy_term_years", "op": "lt", "value": 10}
    mid_term = {"fact": "input:/policy/policy_term_years", "op": "between", "value": [15, 25]}
    high = {"fact": "derived:risk_tier", "op": "eq", "value": "HIGH"}
    elevated = {"fact": "derived:risk_tier", "op": "eq", "value": "ELEVATED"}
    name = {"fact": "input:/customer/name", "op": "eq", "value": "A"}
    assert overlap.overlap(ilp, par, REGISTRY) == overlap.NONE
    assert overlap.overlap(ilp, nftf, REGISTRY) == overlap.EXACT
    assert overlap.overlap({"all": [ilp, replaced]}, not_replaced, REGISTRY) == overlap.NONE
    assert overlap.overlap(long_term, short_term, REGISTRY) == overlap.NONE
    assert overlap.overlap(long_term, mid_term, REGISTRY) == overlap.EXACT
    assert overlap.overlap(high, elevated, REGISTRY) == overlap.NONE
    assert overlap.overlap(ilp, high, REGISTRY) == overlap.MAY  # depends on customer fields
    assert overlap.overlap(ilp, name, REGISTRY) == overlap.MAY
    assert overlap.overlap({"any": [ilp, nftf]}, replaced, REGISTRY) == overlap.MAY
    assert overlap.overlap({"always": True}, ilp, REGISTRY) == overlap.EXACT


def _check(rules: dict[str, Any], scenarios: list[dict[str, Any]]) -> list[lint.Finding]:
    return lint.validate_rule_set(
        lint.RuleSetInput(
            rule_document=rules,
            rule_schema_version=2,
            executable_survey_codes=frozenset(LIVE),
            specs_path=str(SPECS),
            input_schema=SCHEMA,
            program_document=DOCUMENT,
            program_code="POST_SALE_VERIFICATION",
            market_code="SG",
            test_scenarios=scenarios,
        )
    )


def test_the_fixture_rule_set_validates_and_required_coverage_is_enforced() -> None:
    """AC-F005-013, -014, -038 and the test-only restriction (ASN-012)."""
    found = _check(RULES, SCENARIOS)
    assert [f for f in found if f.severity == "E"] == []
    assert {f.code for f in found} == {"ASN-007", "ASN-008"}
    may = [f for f in found if f.code == "ASN-007"]
    assert all(f.params["exact"] is False for f in may)  # calculated fields: "may overlap"
    # An exact overlap needs a scenario in which both rules are true.
    rules = copy.deepcopy(RULES)
    rules["rules"][1]["when"] = {"fact": "input:/policy/is_replacement", "op": "is_true"}
    rules["rules"][1]["then"] = {"survey_code": "PSV_DETAILED"}
    scenarios = [s for s in copy.deepcopy(SCENARIOS) if s["scenario_id"] != "high-risk"]
    for s in scenarios:
        if s["scenario_id"] == "elevated-risk":
            s["expected"] = {**s["expected"], "survey_code": "PSV_DETAILED", "rule_id": "high-risk"}
    pair = {"missing": "overlap", "first": "ilp-nftf", "second": "high-risk"}
    gaps = [f.params for f in _check(rules, scenarios) if f.code == "ASN-014"]
    assert pair in gaps
    both = copy.deepcopy(scenarios[0])
    both["scenario_id"], both["name"] = "remote-ilp-replacement", "Both rules apply"
    both["variables"]["policy"]["is_replacement"] = True
    covered = [f.params for f in _check(rules, [*scenarios, both]) if f.code == "ASN-014"]
    assert pair not in covered
    # A rule that reads an optional field needs a scenario where that information is missing.
    optional = copy.deepcopy(RULES)
    optional["rules"].append(
        {
            "rule_id": "long-term",
            "name": "Long policy term",
            "priority": 50,
            "enabled": True,
            "on_unknown": "BLOCK",
            "when": {"fact": "input:/policy/policy_term_years", "op": "gte", "value": 30},
            "then": {"survey_code": "PSV_ENHANCED"},
        }
    )
    found = _check(optional, SCENARIOS)
    assert "ASN-009" in {f.code for f in found if f.severity == "W"}
    assert {"missing": "rule", "rule_id": "long-term"} in [
        f.params for f in found if f.code == "ASN-014"
    ]
    no_term = [copy.deepcopy(s) for s in SCENARIOS]
    for s in no_term:
        s["variables"]["policy"].pop("policy_term_years", None)
        s["expected"] = engine.actual_of(run(s["variables"], optional))
    assert {"missing": "missing_information"} not in [
        f.params for f in _check(optional, no_term) if f.code == "ASN-014"
    ]
    with_term = [copy.deepcopy(s) for s in SCENARIOS if s["scenario_id"] != "rider-without-cover"]
    long = copy.deepcopy(SCENARIOS[4])
    long["scenario_id"] = "long-term"
    long["variables"]["policy"]["policy_term_years"] = 35
    long["expected"] = engine.actual_of(run(long["variables"], optional))
    assert {"missing": "missing_information"} in [
        f.params for f in _check(optional, [*with_term, long]) if f.code == "ASN-014"
    ]
    # A rule set without any rule asks for no scenario.
    empty = {**RULES, "rules": [], "default": {"action": "PENDING"}}
    assert {f.code for f in _check(empty, [])} == {"ASN-008"}
    # A survey that is not test-only cannot be selected from a program that is not either.
    strict = lint.validate_rule_set(
        lint.RuleSetInput(
            rule_document=empty,
            rule_schema_version=2,
            executable_survey_codes=frozenset(LIVE),
            specs_path=str(SPECS),
            input_schema=SCHEMA,
            program_document=DOCUMENT,
            program_test_only=False,
        )
    )
    assert "ASN-012" in {f.code for f in strict}

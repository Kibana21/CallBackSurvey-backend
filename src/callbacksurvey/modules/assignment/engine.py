"""Deterministic survey selection (configuration-authoring.md §6.3-§6.6). Pure functions.

One evaluator serves intake, re-evaluation, saved test scenarios and the simulator, so what the
simulator explains is what intake does. Nothing here reads a database, a clock or a model.

Order: explicit request, then enabled rules in ascending priority (first TRUE wins; an UNKNOWN
rule either blocks or is skipped, as configured), then the default, then the check that the
chosen survey can actually be used. Several rules may be true; exactly one survey is selected.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from callbacksurvey.modules.conditions import engine as conditions
from callbacksurvey.modules.conditions.engine import ABSENT, Registry

ASSIGNED, PENDING, REQUEST_REJECTED = "ASSIGNED", "PENDING", "REQUEST_REJECTED"
BASES = ("DEFAULT_SURVEY", "REQUESTED_SURVEY", "RULE_MATCH", "MANUAL_SELECTION")
PENDING_REASONS = (
    "NO_DEFAULT_SURVEY",
    "NO_ACTIVE_SURVEY_VERSION",
    "NO_RULE_MATCHED",
    "RULE_INPUT_UNKNOWN",
    "NO_ACTIVE_RULE_SET",
    "SURVEY_VERSION_ON_HOLD",
    "SURVEY_INCOMPATIBLE_WITH_CASE_PROGRAM",
    "EVALUATION_ERROR",
)
RULE_RESULTS = (
    "MATCHED",
    "NOT_MATCHED",
    "UNKNOWN_BLOCKED",
    "UNKNOWN_SKIPPED",
    "DISABLED",
    "NOT_EVALUATED",
)
CHANGE_REASONS = (
    "RULES_PUBLISHED",
    "SURVEY_PUBLISHED",
    "INCORRECT_ASSIGNMENT",
    "SURVEY_VERSION_WITHDRAWN",
    "OPERATIONAL_DECISION",
    "SYNTHETIC_TEST_SETUP",
)
HOLD_REASONS = ("INCORRECT_CONTENT", "DEFECT_FOUND", "COMPLIANCE_WITHDRAWAL", "SYNTHETIC_TEST")


@dataclass(frozen=True)
class Target:
    """What is known about a survey code when a decision is taken."""

    status: str  # AVAILABLE | NOT_LIVE | PLACEHOLDER | ON_HOLD | INCOMPATIBLE
    version_id: uuid.UUID | None = None
    version_no: int | None = None
    content_hash: str | None = None
    title: str | None = None


NOT_LIVE = Target("NOT_LIVE")
Targets = Callable[[str], Target]


@dataclass
class Trace:
    derived_facts: list[dict[str, Any]]
    rules: list[dict[str, Any]]
    outcome: dict[str, Any]
    missing_fields: list[str] = field(default_factory=list)

    @property
    def winner(self) -> str | None:
        return next((r["rule_id"] for r in self.rules if r["winner"]), None)


def is_v2(document: Any) -> bool:
    return isinstance(document, dict) and any(
        k in document for k in ("rules", "default", "explicit_request")
    )


def normalise(document: Mapping[str, Any]) -> dict[str, Any]:
    """Any rule document in version-2 form. A version-1 document (allow-list and default) is a
    version-2 document that accepts an allow-listed request and has no rules."""
    allowed = [str(c) for c in document.get("allowed_survey_codes", []) or []]
    if is_v2(document):
        rules = [r for r in document.get("rules", []) or [] if isinstance(r, dict)]
        default = document.get("default")
        return {
            "allowed_survey_codes": allowed,
            "explicit_request": document.get("explicit_request", "DISABLED"),
            "rules": sorted(
                rules, key=lambda r: (int(r.get("priority", 0)), str(r.get("rule_id")))
            ),
            "default": default if isinstance(default, dict) else {"action": "PENDING"},
            "version": 2,
        }
    code = document.get("default_survey_code")
    return {
        "allowed_survey_codes": allowed,
        "explicit_request": "ALLOW_LISTED",
        "rules": [],
        "default": {"action": "ASSIGN", "survey_code": code} if code else {"action": "PENDING"},
        "version": 1,
    }


def _outcome(
    kind: str,
    step: str,
    *,
    basis: str | None = None,
    survey_code: str | None = None,
    target: Target | None = None,
    pending_reason: str | None = None,
) -> dict[str, Any]:
    assigned = kind == ASSIGNED and target is not None
    return {
        "kind": kind,
        "basis": basis if kind == ASSIGNED else None,
        "survey_code": survey_code,
        "survey_title": target.title if target else None,
        "survey_version_id": target.version_id if assigned and target else None,
        "survey_version_no": target.version_no if assigned and target else None,
        "pending_reason": pending_reason,
        "step": step,
    }


def pending(reason: str, step: str) -> Trace:
    """A decision that never reached the rules (no live rule set, evaluator failure)."""
    return Trace([], [], _outcome(PENDING, step, pending_reason=reason))


def _checked(
    code: str, basis: str, step: str, targets: Targets, *, placeholder_ok: bool
) -> dict[str, Any]:
    """Step 4: the chosen survey must have a live version that can be used."""
    target = targets(code)
    usable = target.status == "AVAILABLE" or (placeholder_ok and target.status == "PLACEHOLDER")
    if usable:
        return _outcome(ASSIGNED, step, basis=basis, survey_code=code, target=target)
    reason = {
        "ON_HOLD": "SURVEY_VERSION_ON_HOLD",
        "INCOMPATIBLE": "SURVEY_INCOMPATIBLE_WITH_CASE_PROGRAM",
    }.get(target.status, "NO_ACTIVE_SURVEY_VERSION")
    return {
        **_outcome(PENDING, "TARGET_CHECK", survey_code=code, pending_reason=reason),
        "survey_title": target.title,
    }


def _rule_entry(rule: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "rule_id": str(rule.get("rule_id")),
        "name": str(rule.get("name")),
        "priority": int(rule.get("priority", 0)),
        "result": "NOT_EVALUATED",
        "survey_code": str((rule.get("then") or {}).get("survey_code")),
        "winner": False,
        "missing_fields": [],
        "condition_result": None,
        "also_matches": False,
        "conditions": [],
    }


def _conditions(
    when: Any, registry: Registry, lookup: conditions.Lookup, with_values: bool
) -> tuple[list[dict[str, Any]], list[str]]:
    """Condition-level results. Configured comparison values are configuration; the customer's
    own value is included only for the simulator, whose input is synthetic by definition."""
    out: list[dict[str, Any]] = []
    missing: list[str] = []
    for leaf in conditions.leaves(when):
        node = leaf.node
        result = conditions.evaluate_leaf(node, registry, lookup)
        entry: dict[str, Any] = {
            "pointer": leaf.pointer,
            "fact": str(node.get("fact")),
            "op": str(node.get("op")),
            "result": result,
        }
        if "value" in node:
            entry["value"] = node["value"]
        if with_values:
            actual = lookup(str(node.get("fact")))
            if actual is not ABSENT and actual is not None:
                entry["actual_value"] = actual
        if result == conditions.UNKNOWN and entry["fact"] not in missing:
            missing.append(entry["fact"])
        out.append(entry)
    return out[:50], missing[:50]


def evaluate(
    *,
    rule_document: Mapping[str, Any],
    registry: Registry,
    lookup: conditions.Lookup,
    derived: list[dict[str, Any]],
    requested_survey_code: str | None,
    targets: Targets,
    simulate: bool = False,
) -> Trace:
    """Evaluate one customer record. `lookup` already answers `derived:` facts.

    For a real decision, rules after the deciding one are `NOT_EVALUATED`. The simulator
    evaluates every rule and marks a later rule that is also true as `also_matches`."""
    doc = normalise(rule_document)
    placeholder_ok = doc["version"] == 1  # CP-02 behaviour of version-1 documents is kept
    entries = [_rule_entry(r) for r in doc["rules"]]
    trace = Trace(derived, entries, {})
    decided: dict[str, Any] | None = None

    if requested_survey_code is not None:
        permitted = (
            doc["explicit_request"] == "ALLOW_LISTED"
            and requested_survey_code in doc["allowed_survey_codes"]
        )
        if not permitted:
            trace.outcome = _outcome(
                REQUEST_REJECTED, "EXPLICIT_REQUEST", survey_code=requested_survey_code
            )
            return trace
        decided = _checked(
            requested_survey_code,
            "REQUESTED_SURVEY",
            "EXPLICIT_REQUEST",
            targets,
            placeholder_ok=placeholder_ok,
        )
        if not simulate:
            for rule, entry in zip(doc["rules"], entries, strict=True):
                if rule.get("enabled") is False:
                    entry["result"] = "DISABLED"
            trace.outcome = decided
            return trace

    for rule, entry in zip(doc["rules"], entries, strict=True):
        if rule.get("enabled") is False:
            entry["result"] = "DISABLED"
            continue
        if decided is not None and not simulate:
            continue
        result = conditions.evaluate(rule.get("when"), registry, lookup)
        entry["condition_result"] = result
        entry["conditions"], entry["missing_fields"] = _conditions(
            rule.get("when"), registry, lookup, simulate
        )
        if result == conditions.TRUE:
            entry["result"] = "MATCHED"
            if decided is None:
                entry["winner"] = True
                decided = _checked(
                    entry["survey_code"], "RULE_MATCH", "RULES", targets, placeholder_ok=False
                )
            else:
                entry["also_matches"] = True
        elif result == conditions.FALSE:
            entry["result"] = "NOT_MATCHED"
        elif rule.get("on_unknown") == "SKIP":
            entry["result"] = "UNKNOWN_SKIPPED"
        else:
            entry["result"] = "UNKNOWN_BLOCKED"
            if decided is None:
                # The platform cannot show that this higher-priority rule does not apply, so it
                # does not guess: the case waits.
                entry["winner"] = True
                decided = _outcome(PENDING, "RULES", pending_reason="RULE_INPUT_UNKNOWN")
                trace.missing_fields = list(entry["missing_fields"])

    if decided is None:
        default = doc["default"]
        if default.get("action") == "ASSIGN" and default.get("survey_code"):
            decided = _checked(
                str(default["survey_code"]),
                "DEFAULT_SURVEY",
                "DEFAULT",
                targets,
                placeholder_ok=placeholder_ok,
            )
        else:
            reason = "NO_RULE_MATCHED" if doc["rules"] else "NO_DEFAULT_SURVEY"
            decided = _outcome(PENDING, "DEFAULT", pending_reason=reason)
    trace.outcome = decided
    return trace


# --- stored forms ---------------------------------------------------------------------------


def summary(trace: Trace) -> dict[str, Any]:
    """INTERNAL part of a stored decision: rule results and the *names* of missing fields."""
    return {
        "outcome": _jsonable(trace.outcome),
        "rules": [
            {
                k: r[k]
                for k in (
                    "rule_id",
                    "name",
                    "priority",
                    "result",
                    "survey_code",
                    "winner",
                    "missing_fields",
                )
            }
            for r in trace.rules
        ],
    }


def detail(trace: Trace, expected_sections: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Protected part: condition-level results and calculated-field codes. No customer value."""
    return {
        "derived_facts": trace.derived_facts,
        "rules": [
            {
                **{
                    k: r[k]
                    for k in (
                        "rule_id",
                        "name",
                        "priority",
                        "result",
                        "survey_code",
                        "winner",
                        "missing_fields",
                        "condition_result",
                    )
                },
                "conditions": [
                    {k: v for k, v in c.items() if k != "actual_value"} for c in r["conditions"]
                ],
            }
            for r in trace.rules
        ],
        "expected_sections": expected_sections or [],
    }


def _jsonable(outcome: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(outcome)
    if out.get("survey_version_id") is not None:
        out["survey_version_id"] = str(out["survey_version_id"])
    return out


# --- test scenarios ---------------------------------------------------------------------------


def actual_of(trace: Trace) -> dict[str, Any]:
    """A trace in the shape a test scenario states its expectation in. `rule_id` is the rule
    that matched and decided; it is null when the default, an explicit request or a rule that
    could not be evaluated decided."""
    o = trace.outcome
    matched = next(
        (r["rule_id"] for r in trace.rules if r["winner"] and r["result"] == "MATCHED"), None
    )
    return {
        "outcome": o["kind"],
        "survey_code": o["survey_code"] if o["kind"] == ASSIGNED else None,
        "pending_reason": o["pending_reason"],
        "rule_id": matched,
    }


def logical_of(trace: Trace) -> dict[str, Any]:
    """What the rules themselves select, before asking whether that survey can be used now.

    A survey that is not live yet, is a placeholder or is on hold is still the survey the rules
    select; whether a case would actually receive it is a separate, operational question
    (`actual_of`). The two are reported side by side and never merged."""
    o = trace.outcome
    actual = actual_of(trace)
    if o["kind"] == PENDING and o["step"] == "TARGET_CHECK" and o["survey_code"]:
        return {
            **actual,
            "outcome": ASSIGNED,
            "survey_code": o["survey_code"],
            "pending_reason": None,
        }
    return actual


def scenario_passes(
    expected: Mapping[str, Any], actual: Mapping[str, Any], logical: Mapping[str, Any] | None = None
) -> bool:
    """Does a saved expectation hold? The expectation is the author's own statement and is never
    rewritten from a result.

    - "This survey": compared with the survey the rules select (`logical`), whatever its
      operational state. The deciding rule is compared only when the author stated one
      (`rule_id` present; null means "no rule: Otherwise or an explicit request").
    - "The case waits": compared with the resulting outcome; the reason is compared only when
      the author stated one.
    - "The request is refused": the outcome alone."""
    logical = logical if logical is not None else actual
    kind = expected.get("outcome")
    if kind == ASSIGNED:
        if logical.get("outcome") != ASSIGNED:
            return False
        if expected.get("survey_code") != logical.get("survey_code"):
            return False
        return "rule_id" not in expected or expected.get("rule_id") == logical.get("rule_id")
    if kind == PENDING:
        if actual.get("outcome") != PENDING:
            return False
        reason = expected.get("pending_reason")
        return reason is None or reason == actual.get("pending_reason")
    return kind == REQUEST_REJECTED and actual.get("outcome") == REQUEST_REJECTED

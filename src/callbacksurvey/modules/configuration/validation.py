"""Configuration validation pipeline (configuration-authoring.md §8): PRG and ASN findings.

One pipeline serves on-demand validation and the authoritative check inside Submit. Findings
carry a code, severity, document, JSON pointer and controlled parameters; configuration holds no
customer data, and findings never echo document values other than codes and field names.

Milestone 1 scope: program input schema and program document (PRG-001..005, -007, -008, -009,
-012) and version-1 rule documents (ASN-001, -004, -015). Calculated fields (PRG-006, -011) and
rule conditions (version-2 rule documents) arrive with Milestones 2 and 3 and are reported as
blocking findings until then, never half-supported.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from callbacksurvey.modules.configuration import facts
from callbacksurvey.modules.configuration.schema import (
    CLASS_ORDER,
    EMPTY_REGISTRY,
    meta_schema,
    rule_schema,
)

LINTER_VERSION = "cp03-m3.0"
MAX_FINDINGS = 1000
PROGRAM_DOCUMENT_RELATIVE = "04-contracts/program-schemas/program-document.v1.schema.json"
CONDITION_RELATIVE = "04-contracts/survey-schemas/condition.v1.schema.json"
EXPOSURES = ("IMMEDIATE", "POST_VERIFICATION", "BACKEND_ONLY")
_DECIMAL_OK = ("1", "0", "10.25", "1.5")
_DECIMAL_BAD = ("a", "1a", "A1", "1e5", "-", " ", "1,5")
_LEAF_TYPES = {"string", "integer", "boolean"}


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str  # E | W | I
    document: str
    pointer: str
    params: dict[str, str | int | bool] = field(default_factory=dict)

    @property
    def ref(self) -> tuple[str, str]:
        return (self.code, self.pointer)


def _e(code: str, document: str, pointer: str, **params: str | int | bool) -> Finding:
    return Finding(code, "E", document, pointer, dict(params))


def _w(code: str, document: str, pointer: str, **params: str | int | bool) -> Finding:
    return Finding(code, "W", document, pointer, dict(params))


def _esc(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _ptr(path: Any) -> str:
    return "".join("/" + _esc(str(p)) for p in path)


@lru_cache(maxsize=4)
def _json(path: str) -> dict[str, Any]:
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict):
        raise ValueError("schema file is not an object")
    return data


@lru_cache(maxsize=2)
def _program_document_validator(specs_path: str) -> Draft202012Validator:
    schema = _json(str(Path(specs_path) / PROGRAM_DOCUMENT_RELATIVE))
    condition = _json(str(Path(specs_path) / CONDITION_RELATIVE))
    registry: Registry[Any] = Registry().with_resources(
        [
            (schema["$id"], Resource.from_contents(schema)),
            (condition["$id"], Resource.from_contents(condition)),
        ]
    )
    return Draft202012Validator(schema, registry=registry)


# --- program input schema -----------------------------------------------------------------


@dataclass(frozen=True)
class Leaf:
    """One customer field: data pointer (`*` for array members), schema pointer and node."""

    data_pointer: str
    schema_pointer: str
    node: dict[str, Any]
    required: bool  # required on every path from the root


def leaves(schema: Any) -> list[Leaf]:
    """Tolerant walk (drafts may be incomplete): never raises on malformed input."""
    out: list[Leaf] = []

    def walk(node: Any, data: str, sp: str, required: bool) -> None:
        if not isinstance(node, dict):
            return
        t = node.get("type")
        if t == "object":
            props = node.get("properties")
            req = node.get("required")
            names = set(req) if isinstance(req, list) else set()
            if isinstance(props, dict):
                for key, child in props.items():
                    walk(
                        child,
                        f"{data}/{_esc(str(key))}",
                        f"{sp}/properties/{_esc(str(key))}",
                        required and key in names,
                    )
        elif t == "array":
            walk(node.get("items"), f"{data}/*", f"{sp}/items", False)
        else:
            out.append(Leaf(data, sp, node, required))

    walk(schema, "", "", True)
    return out


def _compiles(pattern: Any) -> bool:
    if not isinstance(pattern, str) or len(pattern) > 256:
        return False
    try:
        re.compile(pattern)
    except re.error:
        return False
    return True


def _decimal_pattern(pattern: Any) -> bool:
    if not _compiles(pattern):
        return False
    rx = re.compile(str(pattern))
    return any(rx.fullmatch(v) for v in _DECIMAL_OK) and not any(
        rx.fullmatch(v) for v in _DECIMAL_BAD
    )


def _node_findings(schema: Any) -> list[Finding]:
    """PRG-002..005 on every node that can be reached, independent of the meta-schema result."""
    out: list[Finding] = []
    doc = "input_schema"

    def coherent(node: dict[str, Any], sp: str) -> None:
        for lo, hi in (
            ("minLength", "maxLength"),
            ("minimum", "maximum"),
            ("minItems", "maxItems"),
        ):
            a, b = node.get(lo), node.get(hi)
            if isinstance(a, int) and isinstance(b, int) and a > b:
                out.append(_e("PRG-004", doc, f"{sp}/{lo}", reason="min_above_max"))
        enum = node.get("enum")
        if isinstance(enum, list) and (not enum or len({json.dumps(v) for v in enum}) != len(enum)):
            out.append(_e("PRG-004", doc, f"{sp}/enum", reason="enum_empty_or_duplicate"))
        if "pattern" in node and not _compiles(node["pattern"]):
            out.append(_e("PRG-004", doc, f"{sp}/pattern", reason="pattern_invalid"))

    def walk(node: Any, sp: str) -> None:
        if not isinstance(node, dict):
            return
        t = node.get("type")
        if t == "object":
            props = node.get("properties")
            props = props if isinstance(props, dict) else {}
            req = node.get("required")
            if isinstance(req, list):
                for i, name in enumerate(req):
                    if name not in props:
                        out.append(_e("PRG-004", doc, f"{sp}/required/{i}", reason="unknown_field"))
            for key, child in props.items():
                walk(child, f"{sp}/properties/{_esc(str(key))}")
            return
        if t == "array":
            coherent(node, sp)
            walk(node.get("items"), f"{sp}/items")
            return
        coherent(node, sp)
        if t in _LEAF_TYPES:
            for keyword in ("title", "x-classification"):
                if keyword not in node:
                    out.append(_e("PRG-002", doc, sp, missing=keyword))
            if node.get("x-classification") == "SENSITIVE_PII":
                out.append(_e("PRG-003", doc, f"{sp}/x-classification"))
        if "x-value-type" in node and not (
            t == "string"
            and node.get("x-value-type") == "decimal"
            and _decimal_pattern(node.get("pattern"))
        ):
            out.append(_e("PRG-005", doc, f"{sp}/x-value-type"))

    walk(schema, "")
    return out


def _type_of(node: dict[str, Any]) -> str:
    if node.get("x-value-type") == "decimal":
        return "decimal"
    fmt = node.get("format")
    return str(fmt) if fmt in ("date", "date-time") else str(node.get("type"))


def compatibility(schema: Any, published: Any) -> list[Finding]:
    """PRG-007 (breaking for sources) and PRG-008 (classification lowered) against the live
    version. Pointers are schema pointers of the field in the document that still holds it."""
    out: list[Finding] = []
    doc = "input_schema"
    new = {leaf.data_pointer: leaf for leaf in leaves(schema)}
    for pointer, old in {leaf.data_pointer: leaf for leaf in leaves(published)}.items():
        cur = new.get(pointer)
        if cur is None:
            out.append(_w("PRG-007", doc, old.schema_pointer, change="field_removed"))
            continue
        if _type_of(cur.node) != _type_of(old.node):
            out.append(_w("PRG-007", doc, cur.schema_pointer, change="type_changed"))
        old_enum, new_enum = old.node.get("enum"), cur.node.get("enum")
        if isinstance(new_enum, list) and (
            not isinstance(old_enum, list)
            or not {json.dumps(v) for v in old_enum} <= {json.dumps(v) for v in new_enum}
        ):
            out.append(_w("PRG-007", doc, f"{cur.schema_pointer}/enum", change="enum_narrowed"))
        if cur.required and not old.required:
            out.append(_w("PRG-007", doc, cur.schema_pointer, change="optional_to_required"))
        a, b = old.node.get("x-classification"), cur.node.get("x-classification")
        if a in CLASS_ORDER and b in CLASS_ORDER and CLASS_ORDER[str(b)] < CLASS_ORDER[str(a)]:
            out.append(_w("PRG-008", doc, f"{cur.schema_pointer}/x-classification"))
    for pointer, cur in new.items():
        if pointer not in {leaf.data_pointer for leaf in leaves(published)} and cur.required:
            out.append(_w("PRG-007", doc, cur.schema_pointer, change="new_required_field"))
    return out


def validate_program(
    *,
    input_schema: Any,
    program_document: Any,
    test_only: bool,
    published_schema: Any | None,
    specs_path: str,
) -> list[Finding]:
    out: list[Finding] = []
    meta_errors = sorted(
        Draft202012Validator(meta_schema(specs_path), registry=EMPTY_REGISTRY).iter_errors(
            input_schema
        ),
        key=lambda err: list(map(str, err.absolute_path)),
    )
    specific = _node_findings(input_schema)
    out += specific
    explained = any(f.code in {"PRG-002", "PRG-005"} for f in specific) or any(
        f.params.get("reason") == "enum_empty_or_duplicate" for f in specific
    )
    if meta_errors and not explained:
        for err in meta_errors[:20]:
            out.append(_e("PRG-001", "input_schema", _ptr(err.absolute_path)))
    if not test_only:
        out.append(_e("PRG-012", "input_schema", ""))
    doc_errors = sorted(
        _program_document_validator(specs_path).iter_errors(program_document),
        key=lambda err: list(map(str, err.absolute_path)),
    )
    for err in doc_errors[:20]:
        path = list(err.absolute_path)
        # A defect inside a calculated field is reported as such (PRG-006), anything else as a
        # document defect (PRG-001).
        code = "PRG-006" if path[:1] == ["derived_facts"] and len(path) > 1 else "PRG-001"
        out.append(_e(code, "program_document", _ptr(path), reason="not_valid"))
    if isinstance(program_document, dict):
        for code, pointer, reason, name in facts.derived_findings(input_schema, program_document):
            out.append(_e(code, "program_document", pointer, reason=reason, name=name))
        limits = program_document.get("field_sharing_limits")
        if isinstance(limits, dict):
            by_pointer = {f"input:{leaf.data_pointer}": leaf for leaf in leaves(input_schema)}
            for key, level in limits.items():
                pointer = f"/field_sharing_limits/{_esc(str(key))}"
                leaf = by_pointer.get(str(key))
                if leaf is None:
                    out.append(_e("PRG-004", "program_document", pointer, reason="unknown_field"))
                elif (
                    leaf.node.get("x-classification") == "SENSITIVE_PII" and level != "BACKEND_ONLY"
                ):
                    out.append(
                        _e("PRG-004", "program_document", pointer, reason="sharing_not_permitted")
                    )
        out += _field_order_findings(input_schema, program_document.get("field_order"))
    if published_schema is not None and not meta_errors:
        out += compatibility(input_schema, published_schema)
    return out[:MAX_FINDINGS]


def _field_order_findings(input_schema: Any, field_order: Any) -> list[Finding]:
    """PRG-004: the author's field order may only name groups and fields that exist."""
    if not isinstance(field_order, dict):
        return []
    groups: dict[str, set[str]] = {}

    def walk(node: Any, pointer: str) -> None:
        if not isinstance(node, dict):
            return
        if node.get("type") == "array":
            walk(node.get("items"), f"{pointer}/*")
        elif node.get("type") == "object" and isinstance(node.get("properties"), dict):
            groups[pointer] = set(node["properties"])
            for key, child in node["properties"].items():
                walk(child, f"{pointer}/{key}")

    walk(input_schema, "")
    out: list[Finding] = []
    for group, names in field_order.items():
        pointer = f"/field_order/{_esc(str(group))}"
        if group not in groups:
            out.append(_e("PRG-004", "program_document", pointer, reason="unknown_group"))
            continue
        for i, name in enumerate(names if isinstance(names, list) else []):
            if name not in groups[group]:
                out.append(
                    _e("PRG-004", "program_document", f"{pointer}/{i}", reason="unknown_field")
                )
    return out


# --- rule documents -----------------------------------------------------------------------


def looks_like_v2(document: Any) -> bool:
    return isinstance(document, dict) and any(
        k in document for k in ("rules", "default", "explicit_request")
    )


@lru_cache(maxsize=2)
def _rule_v2_validator(specs_path: str) -> Draft202012Validator:
    schema = rule_schema(specs_path, 2)
    condition = _json(str(Path(specs_path) / CONDITION_RELATIVE))
    registry: Registry[Any] = Registry().with_resources(
        [
            (schema["$id"], Resource.from_contents(schema)),
            (condition["$id"], Resource.from_contents(condition)),
        ]
    )
    return Draft202012Validator(schema, registry=registry)


@dataclass(frozen=True)
class RuleSetInput:
    """Everything the rule-set checks need, gathered by the caller (no I/O here)."""

    rule_document: Any
    rule_schema_version: int
    executable_survey_codes: frozenset[str]
    specs_path: str
    placeholder_survey_codes: frozenset[str] = frozenset()
    incompatible: dict[str, str] = field(default_factory=dict)
    input_schema: Any = None
    program_document: Any = None
    program_code: str = ""
    market_code: str = ""
    test_scenarios: Any = ()
    program_test_only: bool = True
    not_test_only_survey_codes: frozenset[str] = frozenset()
    # Shown beside results and never used to judge a test example (a hold is an operational
    # state, not a property of the rules).
    held_survey_codes: frozenset[str] = frozenset()
    survey_titles: dict[str, str] = field(default_factory=dict)


def _survey_findings(data: RuleSetInput, allowed: list[str]) -> list[Finding]:
    """ASN-005 and ASN-015 for every survey the rule set may select."""
    out: list[Finding] = []
    doc = "rule_document"
    for i, code in enumerate(allowed):
        if code in data.incompatible:
            fact, _, reason = data.incompatible[code].rpartition(":")
            out.append(
                _e(
                    "ASN-005",
                    doc,
                    f"/allowed_survey_codes/{i}",
                    survey_code=code,
                    fact=fact,
                    reason=reason,
                )
            )
        if code not in data.executable_survey_codes:
            # A live placeholder (no questions yet) is assigned as in CP-02 but can never start
            # a call; a survey with no live version leaves its cases waiting for assignment.
            state = "placeholder" if code in data.placeholder_survey_codes else "not_live"
            out.append(
                _w("ASN-015", doc, f"/allowed_survey_codes/{i}", survey_code=code, state=state)
            )
        if not data.program_test_only and code not in data.not_test_only_survey_codes:
            out.append(_e("ASN-012", doc, f"/allowed_survey_codes/{i}", survey_code=code))
    return out


def scenario_targets(data: RuleSetInput) -> Any:
    """Survey availability as test scenarios see it: what is live and fits the program now.
    A temporary hold is an operational state, not a property of the rules, and is ignored."""
    from callbacksurvey.modules.assignment import engine as selection

    def target(code: str) -> selection.Target:
        if code in data.incompatible:
            return selection.Target("INCOMPATIBLE")
        if code in data.executable_survey_codes:
            return selection.Target("AVAILABLE")
        if code in data.placeholder_survey_codes:
            return selection.Target("PLACEHOLDER")
        return selection.NOT_LIVE

    return target


_SURVEY_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


def survey_status(data: RuleSetInput, code: str) -> str:
    """Whether a survey can be given to a case of this program right now."""
    if code in data.incompatible:
        return "INCOMPATIBLE"
    if code in data.placeholder_survey_codes:
        return "PLACEHOLDER"
    if code not in data.executable_survey_codes:
        return "NOT_LIVE"
    return "ON_HOLD" if code in data.held_survey_codes else "AVAILABLE"


def survey_options(data: RuleSetInput) -> list[dict[str, Any]]:
    """The surveys of the market as this program's survey selection may use them.

    `fits` is false only for a live survey whose needs the program does not meet (ASN-005). A
    survey that is not live yet is listed with its status: selecting it is a deliberate choice
    that is reported (ASN-015), never a silent one."""
    document = data.rule_document if isinstance(data.rule_document, dict) else {}
    listed = document.get("allowed_survey_codes", [])
    configured = {str(c) for c in (listed if isinstance(listed, list) else [])}
    # A malformed code is reported by ASN-001; it is not something that can be offered.
    codes = sorted(c for c in set(data.survey_titles) | configured if _SURVEY_CODE.match(c))
    return [
        {
            "survey_code": code,
            "title": data.survey_titles.get(code),
            "status": survey_status(data, code),
            "fits": code not in data.incompatible,
            "configured": code in configured,
        }
        for code in codes
    ]


def run_scenarios(data: RuleSetInput) -> list[dict[str, Any]]:
    """Each saved test scenario with its expected and actual result, evaluated by the same
    engine intake uses. `invalid` marks a scenario whose customer record does not fit the
    program; `traces` is for the coverage check and is not part of the report."""
    from callbacksurvey.modules.assignment import engine as selection
    from callbacksurvey.modules.configuration.schema import validate_variables

    out: list[dict[str, Any]] = []
    if not isinstance(data.input_schema, dict) or not isinstance(data.rule_document, dict):
        return out
    registry = facts.program_registry(data.input_schema, data.program_document)
    case = {
        "case:market_code": data.market_code,
        "case:program_code": data.program_code,
        "case:is_synthetic": True,
    }
    scenarios = data.test_scenarios if isinstance(data.test_scenarios, list) else []
    for sc in scenarios:
        if not isinstance(sc, dict):
            continue
        raw_expected = sc.get("expected")
        expected: dict[str, Any] = raw_expected if isinstance(raw_expected, dict) else {}
        entry: dict[str, Any] = {
            "scenario_id": str(sc.get("scenario_id")),
            "name": str(sc.get("name")),
            "passed": False,
            "expected": expected,
            "actual": {
                "outcome": "PENDING",
                "survey_code": None,
                "pending_reason": None,
                "rule_id": None,
            },
            "matched_rule_id": None,
            "logical": None,
            "survey_status": None,
            "invalid": False,
            "trace": None,
        }
        variables = sc.get("variables")
        if validate_variables(data.input_schema, variables):
            entry["invalid"] = True
            out.append(entry)
            continue
        inputs = facts.lookup_in(variables, case)
        derived = facts.evaluate_derived_detail(data.program_document, registry, inputs)
        trace = selection.evaluate(
            rule_document=data.rule_document,
            registry=registry,
            lookup=facts.with_derived(inputs, derived),
            derived=derived,
            requested_survey_code=sc.get("requested_survey_code"),
            targets=scenario_targets(data),
            simulate=True,
        )
        actual = selection.actual_of(trace)
        logical = selection.logical_of(trace)
        entry.update(
            actual=actual,
            matched_rule_id=actual["rule_id"],
            logical=logical,
            survey_status=(
                survey_status(data, str(logical["survey_code"]))
                if logical["outcome"] == "ASSIGNED"
                else None
            ),
            passed=selection.scenario_passes(expected, actual, logical),
            trace=trace,
        )
        out.append(entry)
    return out


def public_scenario_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = (
        "scenario_id",
        "name",
        "passed",
        "expected",
        "actual",
        "matched_rule_id",
        "logical",
        "survey_status",
    )
    return [{k: r[k] for k in keys} for r in results]


def _canonical(condition: Any) -> str:
    return json.dumps(condition, sort_keys=True, separators=(",", ":"))


def validate_rule_set(data: RuleSetInput) -> list[Finding]:
    """`executable_survey_codes`: surveys of the market with a live, executable version.
    `incompatible`: those of them whose needs this program version does not meet (ASN-005)."""
    doc = "rule_document"
    document = data.rule_document
    if not looks_like_v2(document):
        return _validate_rule_set_v1(data)
    errors = sorted(
        _rule_v2_validator(data.specs_path).iter_errors(document),
        key=lambda err: list(map(str, err.absolute_path)),
    )
    if errors:
        return [_e("ASN-001", doc, _ptr(err.absolute_path)) for err in errors[:20]]
    from callbacksurvey.modules.conditions import engine as conditions
    from callbacksurvey.modules.conditions import overlap as overlaps

    out: list[Finding] = []
    allowed: list[str] = list(document["allowed_survey_codes"])
    rules: list[dict[str, Any]] = list(document["rules"])
    registry = facts.program_registry(data.input_schema, data.program_document)
    seen_priority: dict[int, int] = {}
    seen_id: dict[str, int] = {}
    for i, rule in enumerate(rules):
        base = f"/rules/{i}"
        if rule["priority"] in seen_priority:
            out.append(_e("ASN-002", doc, f"{base}/priority", reason="duplicate_priority"))
        seen_priority.setdefault(rule["priority"], i)
        if rule["rule_id"] in seen_id:
            out.append(_e("ASN-002", doc, f"{base}/rule_id", reason="duplicate_rule_id"))
        seen_id.setdefault(rule["rule_id"], i)
        for problem in conditions.check(rule["when"], registry, f"{base}/when"):
            out.append(
                _e("ASN-003", doc, problem.pointer, reason=problem.reason, fact=problem.fact or "")
            )
        if rule["then"]["survey_code"] not in allowed:
            out.append(_e("ASN-004", doc, f"{base}/then/survey_code"))
        if rule["on_unknown"] == "SKIP":
            out.append(_w("ASN-008", doc, f"{base}/on_unknown", reason="skip_when_missing"))
        elif rule["enabled"]:
            for leaf in conditions.may_be_unknown(rule["when"], registry, f"{base}/when")[:1]:
                out.append(_w("ASN-009", doc, leaf.pointer, fact=str(leaf.node.get("fact"))))
    default = document["default"]
    if default["action"] == "ASSIGN" and default["survey_code"] not in allowed:
        out.append(_e("ASN-004", doc, "/default/survey_code"))
    if default["action"] == "PENDING":
        out.append(_w("ASN-008", doc, "/default", reason="default_waits"))
    if document["explicit_request"] == "ALLOW_LISTED":
        out.append(_w("ASN-013", doc, "/explicit_request"))
    out += _survey_findings(data, allowed)

    # Reachability and overlaps, over enabled rules in the order they are evaluated.
    order = sorted(
        (i for i, r in enumerate(rules) if r["enabled"]),
        key=lambda i: (rules[i]["priority"], rules[i]["rule_id"]),
    )
    pairs: list[tuple[str, str]] = []
    for position, i in enumerate(order):
        rule = rules[i]
        for j in order[:position]:
            earlier = rules[j]
            if conditions.is_always(earlier["when"]) or _canonical(earlier["when"]) == _canonical(
                rule["when"]
            ):
                out.append(
                    _e(
                        "ASN-006",
                        doc,
                        f"/rules/{i}",
                        rule_id=rule["rule_id"],
                        after=earlier["rule_id"],
                    )
                )
                break
            if earlier["then"]["survey_code"] == rule["then"]["survey_code"]:
                continue
            kind = overlaps.overlap(earlier["when"], rule["when"], registry)
            if kind != overlaps.NONE:
                exact = kind == overlaps.EXACT
                out.append(
                    Finding(
                        "ASN-007",
                        "I",
                        doc,
                        f"/rules/{i}",
                        {"first": earlier["rule_id"], "second": rule["rule_id"], "exact": exact},
                    )
                )
                if exact:
                    pairs.append((earlier["rule_id"], rule["rule_id"]))
    if any(f.severity == "E" for f in out):
        return out[:MAX_FINDINGS]  # scenarios are judged only against a rule set that is sound
    out += _scenario_findings(data, rules, order, pairs, registry)
    return out[:MAX_FINDINGS]


def _scenario_findings(
    data: RuleSetInput,
    rules: list[dict[str, Any]],
    order: list[int],
    pairs: list[tuple[str, str]],
    registry: dict[str, Any],
) -> list[Finding]:
    """ASN-010 (a scenario fails or does not fit the program) and ASN-014 (required coverage)."""
    from callbacksurvey.modules.conditions import engine as conditions

    doc = "test_scenarios"
    out: list[Finding] = []
    results = run_scenarios(data)
    for n, r in enumerate(results):
        if r["invalid"]:
            out.append(
                _e(
                    "ASN-010",
                    doc,
                    f"/{n}/variables",
                    scenario_id=r["scenario_id"],
                    reason="customer_record_invalid",
                )
            )
        elif not r["passed"]:
            out.append(
                _e(
                    "ASN-010",
                    doc,
                    f"/{n}/expected",
                    scenario_id=r["scenario_id"],
                    reason="result_differs",
                )
            )
    if not order:
        # Nothing to choose between: a rule set without an enabled rule sends every case to
        # its "otherwise" outcome, so required coverage starts with the first rule.
        return out
    traces = [r["trace"] for r in results if r["trace"] is not None]
    # Coverage is about the rules: a rule is covered when an example reaches it, whether or not
    # the survey it selects can be used at this moment.
    decided = {r["logical"]["rule_id"] for r in results if r["logical"] is not None}
    for i in order:
        if rules[i]["rule_id"] not in decided:
            out.append(_e("ASN-014", doc, "", missing="rule", rule_id=rules[i]["rule_id"]))
    took_default = any(
        tr.winner is None and tr.outcome["step"] in ("DEFAULT", "TARGET_CHECK") for tr in traces
    )
    if not took_default:
        out.append(_e("ASN-014", doc, "", missing="default"))
    reads_optional = any(conditions.may_be_unknown(rules[i]["when"], registry) for i in order)
    if reads_optional and not any(any(r["missing_fields"] for r in t.rules) for t in traces):
        out.append(_e("ASN-014", doc, "", missing="missing_information"))
    for first, second in pairs:
        both = any(
            {first, second} <= {r["rule_id"] for r in t.rules if r["result"] == "MATCHED"}
            for t in traces
        )
        if not both:
            out.append(_e("ASN-014", doc, "", missing="overlap", first=first, second=second))
    if data.rule_document["explicit_request"] == "ALLOW_LISTED" and not any(
        t.outcome["kind"] == "REQUEST_REJECTED" for t in traces
    ):
        out.append(_e("ASN-014", doc, "", missing="request_rejected"))
    return out


def _validate_rule_set_v1(data: RuleSetInput) -> list[Finding]:
    doc = "rule_document"
    rule_document = data.rule_document
    errors = sorted(
        Draft202012Validator(rule_schema(data.specs_path, 1), registry=EMPTY_REGISTRY).iter_errors(
            rule_document
        ),
        key=lambda err: list(map(str, err.absolute_path)),
    )
    if errors:
        return [_e("ASN-001", doc, _ptr(err.absolute_path)) for err in errors[:20]]
    out: list[Finding] = []
    allowed: list[str] = list(rule_document["allowed_survey_codes"])
    default = rule_document.get("default_survey_code")
    if default is not None and default not in allowed:
        out.append(_e("ASN-004", doc, "/default_survey_code"))
    out += _survey_findings(data, allowed)
    if default is None:
        out.append(_w("ASN-008", doc, "/default_survey_code"))
    return out


# --- report -------------------------------------------------------------------------------


def report(
    findings: list[Finding], acknowledged: frozenset[tuple[str, str]] = frozenset()
) -> dict[str, Any]:
    """Counts and the serialisable finding list (contract `ValidationReport` body fields)."""
    items = [
        {
            "code": f.code,
            "severity": f.severity,
            "document": f.document,
            "pointer": f.pointer,
            "params": f.params,
            "acknowledged": f.severity == "W" and f.ref in acknowledged,
        }
        for f in findings[:MAX_FINDINGS]
    ]
    errors = sum(1 for f in findings if f.severity == "E")
    return {
        "linter_version": LINTER_VERSION,
        "error_count": errors,
        "warning_count": sum(1 for f in findings if f.severity == "W"),
        "info_count": sum(1 for f in findings if f.severity == "I"),
        "submittable": errors == 0,
        "findings": items,
        "path_summary": None,
        "scenario_results": [],
    }


def unacknowledged(
    findings: list[Finding], acknowledged: frozenset[tuple[str, str]]
) -> list[Finding]:
    return [f for f in findings if f.severity == "W" and f.ref not in acknowledged]

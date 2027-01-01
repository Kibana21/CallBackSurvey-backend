"""Facts a program version produces (configuration-authoring.md §4.1-§4.2): customer fields
(`input:`), calculated fields (`derived:`) and the platform's `case:` facts.

Pure functions over the program's documents. Calculated fields are decision tables evaluated
deterministically by the platform; no model ever infers them.
"""

from __future__ import annotations

from typing import Any

from callbacksurvey.modules.conditions import engine
from callbacksurvey.modules.conditions.engine import ABSENT, FactType, Registry
from callbacksurvey.modules.configuration.schema import CLASS_ORDER

CASE_FACTS: dict[str, FactType] = {
    "case:market_code": FactType("string", optional=False, label="Market"),
    "case:program_code": FactType("string", optional=False, label="Program"),
    "case:is_synthetic": FactType("boolean", optional=False, label="Synthetic case"),
}
EXPOSURES = ("IMMEDIATE", "POST_VERIFICATION", "BACKEND_ONLY")
EXPOSURE_ORDER = {name: i for i, name in enumerate(EXPOSURES)}


def _esc(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _scalar(node: dict[str, Any], *, optional: bool, label: str | None = None) -> FactType | None:
    cls = node.get("x-classification")
    common: dict[str, Any] = {
        "optional": optional,
        "label": label or (node.get("title") if isinstance(node.get("title"), str) else None),
        "classification": cls if isinstance(cls, str) else None,
    }
    t = node.get("type")
    if t == "boolean":
        return FactType("boolean", **common)
    if t == "integer":
        lo, hi = node.get("minimum"), node.get("maximum")
        return FactType(
            "integer",
            minimum=lo if isinstance(lo, int) else None,
            maximum=hi if isinstance(hi, int) else None,
            **common,
        )
    if t != "string":
        return None
    if node.get("x-value-type") == "decimal":
        return FactType("decimal", **common)
    if node.get("format") in ("date", "date-time"):
        return FactType(str(node["format"]), **common)
    enum = node.get("enum")
    if isinstance(enum, list) and all(isinstance(v, str) for v in enum):
        return FactType("enum", enum=tuple(enum), **common)
    return FactType("string", **common)


def input_facts(input_schema: Any) -> dict[str, FactType]:
    """`input:` + JSON Pointer -> type, for every customer field a condition or wording can use.
    A list is one fact (of its entries); a repeating group is one fact with item fields."""
    out: dict[str, FactType] = {}

    def walk(node: Any, pointer: str, required: bool) -> None:
        if not isinstance(node, dict):
            return
        t = node.get("type")
        title = node.get("title") if isinstance(node.get("title"), str) else None
        if t == "object":
            props = node.get("properties")
            names = set(node["required"]) if isinstance(node.get("required"), list) else set()
            for key, child in props.items() if isinstance(props, dict) else ():
                walk(child, f"{pointer}/{_esc(str(key))}", required and key in names)
            return
        name = f"input:{pointer}"
        if t == "array":
            items = node.get("items")
            if not isinstance(items, dict):
                return
            if items.get("type") == "object":
                props = items.get("properties")
                fields = {
                    str(k): f
                    for k, v in (props.items() if isinstance(props, dict) else ())
                    if isinstance(v, dict) and (f := _scalar(v, optional=True)) is not None
                }
                out[name] = FactType(
                    "object_array", optional=not required, fields=fields, label=title
                )
            else:
                item = _scalar(items, optional=False)
                if item is not None:
                    out[name] = FactType(
                        "array",
                        optional=not required,
                        item=item,
                        label=title,
                        classification=item.classification,
                    )
            return
        fact = _scalar(node, optional=not required)
        if fact is not None:
            out[name] = fact

    walk(input_schema, "", True)
    return out


def derived_facts(program_document: Any) -> dict[str, FactType]:
    out: dict[str, FactType] = {}
    items = program_document.get("derived_facts") if isinstance(program_document, dict) else None
    for d in items if isinstance(items, list) else ():
        if isinstance(d, dict) and isinstance(d.get("name"), str):
            values = d.get("values")
            cls = d.get("x-classification")
            out[f"derived:{d['name']}"] = FactType(
                "enum",
                enum=tuple(v for v in values if isinstance(v, str))
                if isinstance(values, list)
                else (),
                optional=False,  # a calculated field always has a value (its default)
                label=d.get("title") if isinstance(d.get("title"), str) else None,
                classification=cls if isinstance(cls, str) else None,
            )
    return out


def program_registry(input_schema: Any, program_document: Any) -> dict[str, FactType]:
    return {**input_facts(input_schema), **derived_facts(program_document), **CASE_FACTS}


def lookup_in(variables: Any, case: dict[str, Any] | None = None) -> engine.Lookup:
    """Fact lookup over a validated `variables` document (and the platform's case facts)."""

    def get(fact: str) -> Any:
        if fact.startswith("case:"):
            return (case or {}).get(fact, ABSENT)
        if not fact.startswith("input:"):
            return ABSENT
        cur: Any = variables
        for part in fact[len("input:") :].split("/")[1:]:
            key = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(cur, dict) or key not in cur:
                return ABSENT
            cur = cur[key]
        return cur

    return get


def evaluate_derived(
    program_document: Any, registry: Registry, lookup: engine.Lookup
) -> dict[str, str]:
    """Calculated field name -> value: the first row whose condition is TRUE, else the default.
    Rows that evaluate UNKNOWN are skipped (program-document.v1)."""
    out: dict[str, str] = {}
    items = program_document.get("derived_facts") if isinstance(program_document, dict) else None
    for d in items if isinstance(items, list) else ():
        value = d.get("default")
        for row in d.get("rows", ()):
            if engine.evaluate(row.get("when"), registry, lookup) == engine.TRUE:
                value = row.get("value")
                break
        out[str(d.get("name"))] = str(value)
    return out


UNRESOLVED = "UNRESOLVED"


def evaluate_derived_detail(
    program_document: Any, registry: Registry, lookup: engine.Lookup
) -> list[dict[str, Any]]:
    """Each calculated field with its value, label and the decision-table row that set it
    (None = the default). Deterministic: same documents and inputs, same result."""
    out: list[dict[str, Any]] = []
    items = program_document.get("derived_facts") if isinstance(program_document, dict) else None
    for d in items if isinstance(items, list) else ():
        if not isinstance(d, dict):
            continue
        value, matched = d.get("default"), None
        for i, row in enumerate(d.get("rows", ()) or ()):
            if engine.evaluate(row.get("when"), registry, lookup) == engine.TRUE:
                value, matched = row.get("value"), i
                break
        cls = d.get("x-classification")
        out.append(
            {
                "name": str(d.get("name")),
                "title": d.get("title") if isinstance(d.get("title"), str) else None,
                # Never assumed INTERNAL: a field without a valid label is treated as protected.
                "classification": cls if cls in CLASS_ORDER else "CONFIDENTIAL",
                "value": str(value) if value is not None else UNRESOLVED,
                "matched_row": matched,
            }
        )
    return out


def with_derived(lookup: engine.Lookup, derived: list[dict[str, Any]]) -> engine.Lookup:
    """A lookup that also answers `derived:` facts. A calculated field left `UNRESOLVED` has no
    value, so a comparison on it is UNKNOWN rather than a guess."""
    values = {f"derived:{d['name']}": d["value"] for d in derived}

    def get(fact: str) -> Any:
        if fact.startswith("derived:"):
            value = values.get(fact, ABSENT)
            return ABSENT if value == UNRESOLVED else value
        return lookup(fact)

    return get


def derived_findings(input_schema: Any, program_document: Any) -> list[tuple[str, str, str, str]]:
    """(code, pointer, reason, name) for PRG-006 and PRG-011 on a schema-valid document."""
    out: list[tuple[str, str, str, str]] = []
    items = program_document.get("derived_facts") if isinstance(program_document, dict) else None
    if not isinstance(items, list):
        return out
    inputs: dict[str, FactType] = {**input_facts(input_schema), **CASE_FACTS}
    seen: set[str] = set()
    for i, d in enumerate(items):
        if not isinstance(d, dict):
            continue
        base = f"/derived_facts/{i}"
        name = str(d.get("name"))
        if name in seen:
            out.append(("PRG-006", f"{base}/name", "duplicate_name", name))
        seen.add(name)
        raw_values = d.get("values")
        values: list[Any] = raw_values if isinstance(raw_values, list) else []
        if "default" not in d:
            out.append(("PRG-006", base, "default_missing", name))
        elif d["default"] not in values:
            out.append(("PRG-006", f"{base}/default", "value_not_declared", name))
        highest = 0
        raw_rows = d.get("rows")
        rows: list[Any] = raw_rows if isinstance(raw_rows, list) else []
        for j, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            if row.get("value") not in values:
                out.append(("PRG-006", f"{base}/rows/{j}/value", "value_not_declared", name))
            for problem in engine.check(row.get("when"), inputs, f"{base}/rows/{j}/when"):
                reason = problem.reason
                if problem.fact and problem.fact.startswith("derived:"):
                    reason = "reads_calculated_field"
                out.append(("PRG-006", problem.pointer, reason, name))
            for fact in engine.facts(row.get("when")):
                cls = inputs[fact].classification if fact in inputs else None
                highest = max(highest, CLASS_ORDER.get(cls or "INTERNAL", 0))
        own = d.get("x-classification")
        if own not in CLASS_ORDER:
            out.append(("PRG-011", base, "classification_missing", name))
        elif CLASS_ORDER[str(own)] < highest:
            out.append(("PRG-011", f"{base}/x-classification", "classification_too_low", name))
    return out


def default_exposure(classification: str | None) -> str:
    """Most open sharing level a field takes by default for its data protection label (§4.4)."""
    if classification == "INTERNAL":
        return "IMMEDIATE"
    return "BACKEND_ONLY" if classification == "SENSITIVE_PII" else "POST_VERIFICATION"


def sharing_limit(program_document: Any, fact: str, classification: str | None) -> str:
    limits = (
        program_document.get("field_sharing_limits") if isinstance(program_document, dict) else None
    )
    level = limits.get(fact) if isinstance(limits, dict) else None
    return str(level) if level in EXPOSURES else default_exposure(classification)

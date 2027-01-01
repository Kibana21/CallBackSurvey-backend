"""Can two conditions both be true for the same input? (configuration-authoring.md §6.4)

Exact for conditions that are a single comparison or an "all of" list of comparisons on
choice, yes/no and whole-number fields; conservative ("may overlap") for anything else. It
informs authors and checkers and never blocks.
"""

from __future__ import annotations

from typing import Any

from callbacksurvey.modules.conditions.engine import Registry, is_always, is_leaf

NONE, EXACT, MAY = "NONE", "EXACT", "MAY"
_INF = float("inf")


def _conjunction(condition: Any) -> list[dict[str, Any]] | None:
    """The comparisons of a condition that is one comparison or nested "all of" lists."""
    if is_always(condition):
        return []
    if is_leaf(condition):
        return [condition]
    if isinstance(condition, dict) and isinstance(condition.get("all"), list):
        out: list[dict[str, Any]] = []
        for child in condition["all"]:
            inner = _conjunction(child)
            if inner is None:
                return None
            out += inner
        return out
    return None


def _domain(leaf: dict[str, Any], registry: Registry) -> tuple[str, Any] | None:
    """("set", values) or ("range", (low, high)) a comparison allows; None when not exact."""
    t = registry.get(str(leaf.get("fact")))
    op, value = leaf.get("op"), leaf.get("value")
    if t is None:
        return None
    if t.kind == "boolean":
        return ("set", {op == "is_true"}) if op in ("is_true", "is_false") else None
    if t.kind == "enum":
        universe = set(t.enum)
        if op == "eq":
            return "set", {value}
        if op == "ne":
            return "set", universe - {value}
        if op == "in" and isinstance(value, list):
            return "set", set(value)
        if op == "not_in" and isinstance(value, list):
            return "set", universe - set(value)
        return None
    if t.kind == "integer":
        if op == "in" and isinstance(value, list):
            return "set", set(value)
        if op == "between" and isinstance(value, list) and len(value) == 2:
            return "range", (value[0], value[1])
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return {
            "eq": ("range", (value, value)),
            "gt": ("range", (value + 1, _INF)),
            "gte": ("range", (value, _INF)),
            "lt": ("range", (-_INF, value - 1)),
            "lte": ("range", (-_INF, value)),
        }.get(str(op))
    return None


def _meet(a: tuple[str, Any], b: tuple[str, Any]) -> tuple[str, Any]:
    if a[0] == "set" and b[0] == "set":
        return "set", a[1] & b[1]
    if a[0] == "range" and b[0] == "range":
        return "range", (max(a[1][0], b[1][0]), min(a[1][1], b[1][1]))
    values, bounds = (a[1], b[1]) if a[0] == "set" else (b[1], a[1])
    return "set", {v for v in values if bounds[0] <= v <= bounds[1]}


def _empty(domain: tuple[str, Any]) -> bool:
    return not domain[1] if domain[0] == "set" else domain[1][0] > domain[1][1]


def overlap(a: Any, b: Any, registry: Registry) -> str:
    """NONE (never both true), EXACT (an input exists for which both are true) or MAY."""
    left, right = _conjunction(a), _conjunction(b)
    if left is None or right is None:
        return MAY
    exact = True
    allowed: dict[str, tuple[str, Any]] = {}
    for leaf in left + right:
        domain = _domain(leaf, registry)
        fact = str(leaf.get("fact"))
        if not fact.startswith("input:"):
            # A calculated field depends on the customer fields it is computed from, so two
            # conditions that look independent may never both hold: reported as "may overlap".
            exact = False
        if domain is None:
            exact = False
            continue
        allowed[fact] = _meet(allowed[fact], domain) if fact in allowed else domain
        if _empty(allowed[fact]):
            return NONE
    return EXACT if exact else MAY

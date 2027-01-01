"""Type checker and three-valued evaluator for `condition.v1`.

A condition is `{"all": [...]}`, `{"any": [...]}`, `{"not": c}`, `{"always": true}` or a leaf
`{"fact", "op", "value" | "where"}`. The JSON Schema fixes the shape; this module checks meaning:
every fact has a producer, every operator fits the fact's type, every value is valid for it.

Evaluation never guesses: a comparison on a fact without a value is UNKNOWN (§6.2).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

TRUE, FALSE, UNKNOWN = "TRUE", "FALSE", "UNKNOWN"
MAX_DEPTH = 4
MAX_LEAVES = 50
ABSENT: Any = object()

PRESENCE = frozenset({"is_present", "is_absent"})
_TEXT = frozenset({"eq", "ne", "in", "not_in"})
_NUMBER = frozenset({"eq", "ne", "gt", "gte", "lt", "lte", "between", "in"})
_DATE = frozenset({"before", "after", "on_or_before", "on_or_after", "between"})
_COUNT = frozenset({"is_empty", "count_gte", "count_lte"})
OPERATORS: dict[str, frozenset[str]] = {
    "string": _TEXT,
    "enum": _TEXT,
    "integer": _NUMBER,
    "decimal": _NUMBER,
    "boolean": frozenset({"is_true", "is_false"}),
    "date": _DATE,
    "date-time": _DATE,
    "array": _COUNT | {"contains", "contains_any", "contains_all"},
    "object_array": _COUNT | {"any_item", "all_items"},
}
LIST_VALUE = frozenset({"in", "not_in", "contains_any", "contains_all", "between"})
NO_VALUE = frozenset({"is_true", "is_false", "is_present", "is_absent", "is_empty"})


@dataclass(frozen=True)
class FactType:
    """What the registry knows about one fact."""

    kind: str  # a key of OPERATORS
    enum: tuple[str, ...] = ()
    optional: bool = True  # may have no value when the condition is evaluated
    item: FactType | None = None  # array: type of each entry
    fields: Mapping[str, FactType] = field(default_factory=dict)  # object_array: item fields
    minimum: int | None = None
    maximum: int | None = None
    label: str | None = None
    classification: str | None = None


Registry = Mapping[str, FactType]


@dataclass(frozen=True)
class Problem:
    pointer: str
    reason: str  # unknown_fact | invalid_operator | invalid_value | too_deep | too_many_conditions
    fact: str | None = None


@dataclass(frozen=True)
class Leaf:
    pointer: str
    node: Mapping[str, Any]
    guarded: bool  # an enclosing `all` also requires the same fact to be present


def is_leaf(node: Any) -> bool:
    return isinstance(node, dict) and "fact" in node


def leaves(condition: Any, pointer: str = "") -> Iterator[Leaf]:
    """Every comparison of a condition (nested `where` conditions are not descended into)."""

    def walk(node: Any, ptr: str, present: frozenset[str]) -> Iterator[Leaf]:
        if not isinstance(node, dict):
            return
        if is_leaf(node):
            yield Leaf(ptr, node, str(node.get("fact")) in present)
        elif isinstance(node.get("all"), list):
            here = present | {
                str(c.get("fact"))
                for c in node["all"]
                if is_leaf(c) and c.get("op") == "is_present"
            }
            for i, child in enumerate(node["all"]):
                yield from walk(child, f"{ptr}/all/{i}", here)
        elif isinstance(node.get("any"), list):
            for i, child in enumerate(node["any"]):
                yield from walk(child, f"{ptr}/any/{i}", present)
        elif "not" in node:
            yield from walk(node["not"], f"{ptr}/not", frozenset())

    yield from walk(condition, pointer, frozenset())


def facts(condition: Any) -> list[str]:
    return [str(leaf.node["fact"]) for leaf in leaves(condition)]


def is_always(condition: Any) -> bool:
    return isinstance(condition, dict) and condition.get("always") is True


def size(condition: Any) -> tuple[int, int]:
    """(nesting depth, number of comparisons); a single comparison has depth 1."""

    def walk(node: Any) -> tuple[int, int]:
        if not isinstance(node, dict) or is_leaf(node) or is_always(node):
            inner = walk(node["where"]) if isinstance(node, dict) and "where" in node else (0, 0)
            return 1 + inner[0], 1 + inner[1]
        children = node.get("all") or node.get("any") or ([node["not"]] if "not" in node else [])
        sizes = [walk(c) for c in children] or [(0, 0)]
        return 1 + max(d for d, _ in sizes), sum(n for _, n in sizes)

    return walk(condition)


# --- values ---------------------------------------------------------------------------------


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | str):
        return None
    try:
        out = Decimal(value) if isinstance(value, int) else Decimal(value.strip())
    except (InvalidOperation, ValueError):
        return None
    return out if out.is_finite() else None


def _moment(kind: str, value: Any) -> date | datetime | None:
    if not isinstance(value, str):
        return None
    try:
        if kind == "date":
            return date.fromisoformat(value)
        return datetime.fromisoformat(value.replace("z", "Z").replace("Z", "+00:00"))
    except ValueError:
        return None


def _scalar_ok(t: FactType, value: Any) -> bool:
    """Is `value` a valid comparison value for a fact of type `t`?"""
    if t.kind == "enum":
        return isinstance(value, str) and value in t.enum
    if t.kind == "string":
        return isinstance(value, str)
    if t.kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        return (t.minimum is None or value >= t.minimum) and (
            t.maximum is None or value <= t.maximum
        )
    if t.kind == "decimal":
        return _decimal(value) is not None
    if t.kind in ("date", "date-time"):
        return _moment(t.kind, value) is not None
    return False


def _count_ok(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


# --- type checking --------------------------------------------------------------------------


def check(condition: Any, registry: Registry, pointer: str = "") -> list[Problem]:
    """Problems of a condition whose shape already satisfies the JSON Schema."""
    out: list[Problem] = []
    depth, count = size(condition)
    if depth > MAX_DEPTH:
        out.append(Problem(pointer, "too_deep"))
    if count > MAX_LEAVES:
        out.append(Problem(pointer, "too_many_conditions"))
    for leaf in leaves(condition, pointer):
        out += check_leaf(leaf.node, registry, leaf.pointer)
    return out


def check_leaf(node: Mapping[str, Any], registry: Registry, pointer: str) -> list[Problem]:
    name, op = str(node.get("fact")), str(node.get("op"))
    t = registry.get(name)
    if t is None:
        return [Problem(pointer, "unknown_fact", name)]
    if op in PRESENCE:
        return []
    if op not in OPERATORS.get(t.kind, frozenset()):
        return [Problem(f"{pointer}/op", "invalid_operator", name)]
    value = node.get("value")
    bad = [Problem(f"{pointer}/value", "invalid_value", name)]
    if op in NO_VALUE:
        return []
    if op in ("any_item", "all_items"):
        inner = {f"item:{k}": v for k, v in t.fields.items()}
        return check(node.get("where"), inner, f"{pointer}/where")
    if op in ("count_gte", "count_lte"):
        return [] if _count_ok(value) else bad
    target = t.item if t.kind == "array" and t.item is not None else t
    if op in LIST_VALUE:
        if not isinstance(value, list) or not all(_scalar_ok(target, v) for v in value):
            return bad
        if op == "between":
            lo, hi = _comparable(target, value[0]), _comparable(target, value[1])
            if lo is None or hi is None or lo > hi:
                return bad
        return []
    return [] if _scalar_ok(target, value) else bad


def may_be_unknown(condition: Any, registry: Registry, pointer: str = "") -> list[Leaf]:
    """Comparisons that read an optional fact with no `is_present` guard (SUR-023, ASN-009)."""
    out = []
    for leaf in leaves(condition, pointer):
        t = registry.get(str(leaf.node.get("fact")))
        if (
            t is not None
            and t.optional
            and leaf.node.get("op") not in PRESENCE
            and not leaf.guarded
        ):
            out.append(leaf)
    return out


# --- evaluation -----------------------------------------------------------------------------


def _comparable(t: FactType, value: Any) -> Any:
    if t.kind in ("integer", "decimal"):
        return _decimal(value)
    if t.kind in ("date", "date-time"):
        return _moment(t.kind, value)
    return value


def _tri(value: bool) -> str:
    return TRUE if value else FALSE


def _negate(value: str) -> str:
    return {TRUE: FALSE, FALSE: TRUE}.get(value, UNKNOWN)


Lookup = Callable[[str], Any]  # fact -> its value, or ABSENT


def evaluate(condition: Any, registry: Registry, lookup: Lookup) -> str:
    """TRUE, FALSE or UNKNOWN. A fact the registry does not know evaluates UNKNOWN."""
    if not isinstance(condition, dict):
        return UNKNOWN
    if is_always(condition):
        return TRUE
    if isinstance(condition.get("all"), list):
        results = [evaluate(c, registry, lookup) for c in condition["all"]]
        return FALSE if FALSE in results else UNKNOWN if UNKNOWN in results else TRUE
    if isinstance(condition.get("any"), list):
        results = [evaluate(c, registry, lookup) for c in condition["any"]]
        return TRUE if TRUE in results else UNKNOWN if UNKNOWN in results else FALSE
    if "not" in condition:
        return _negate(evaluate(condition["not"], registry, lookup))
    if is_leaf(condition):
        return evaluate_leaf(condition, registry, lookup)
    return UNKNOWN


def evaluate_leaf(node: Mapping[str, Any], registry: Registry, lookup: Lookup) -> str:
    name, op = str(node.get("fact")), str(node.get("op"))
    t = registry.get(name)
    actual = lookup(name) if t is not None else ABSENT
    present = actual is not ABSENT and actual is not None
    if op == "is_present":
        return _tri(present)
    if op == "is_absent":
        return _tri(not present)
    if t is None or not present:
        return UNKNOWN
    value = node.get("value")
    try:
        return _compare(t, op, actual, value, node.get("where"))
    except (TypeError, ValueError, InvalidOperation):
        return UNKNOWN


def _compare(t: FactType, op: str, actual: Any, value: Any, where: Any) -> str:
    if op == "is_true":
        return _tri(actual is True)
    if op == "is_false":
        return _tri(actual is False)
    if t.kind in ("array", "object_array"):
        items = list(actual) if isinstance(actual, list | tuple) else []
        if op == "is_empty":
            return _tri(not items)
        if op == "count_gte":
            return _tri(len(items) >= int(value))
        if op == "count_lte":
            return _tri(len(items) <= int(value))
        if op in ("any_item", "all_items"):
            inner = {f"item:{k}": v for k, v in t.fields.items()}
            results = [evaluate(where, inner, _item_lookup(item)) for item in items]
            if op == "any_item":
                return TRUE if TRUE in results else UNKNOWN if UNKNOWN in results else FALSE
            return FALSE if FALSE in results else UNKNOWN if UNKNOWN in results else TRUE
        if op == "contains":
            return _tri(value in items)
        if op == "contains_any":
            return _tri(any(v in items for v in value))
        if op == "contains_all":
            return _tri(all(v in items for v in value))
        return UNKNOWN
    left = _comparable(t, actual)
    if left is None:
        return UNKNOWN
    if op == "between":
        lo, hi = _comparable(t, value[0]), _comparable(t, value[1])
        return _tri(lo <= left <= hi)
    if op in ("in", "not_in"):
        found = any(left == _comparable(t, v) for v in value)
        return _tri(found if op == "in" else not found)
    right = _comparable(t, value)
    if right is None:
        return UNKNOWN
    if op == "eq":
        return _tri(left == right)
    if op == "ne":
        return _tri(left != right)
    if op in ("gt", "after"):
        return _tri(left > right)
    if op in ("lt", "before"):
        return _tri(left < right)
    if op in ("gte", "on_or_after"):
        return _tri(left >= right)
    if op in ("lte", "on_or_before"):
        return _tri(left <= right)
    return UNKNOWN


def _item_lookup(item: Any) -> Lookup:
    return lambda fact: _item_value(item, fact)


def _item_value(item: Any, fact: str) -> Any:
    if not isinstance(item, dict):
        return ABSENT
    return item.get(fact.removeprefix("item:"), ABSENT)


def implied_values(condition: Any) -> dict[str, Any]:
    """Facts whose value is fixed whenever the condition is TRUE (simple, exact cases only):
    `is_true`, `is_false`, `eq`, a one-value `in`, and any of those joined by `all`."""
    out: dict[str, Any] = {}
    if not isinstance(condition, dict):
        return out
    if isinstance(condition.get("all"), list):
        for child in condition["all"]:
            out.update(implied_values(child))
    elif is_leaf(condition):
        op, name = condition.get("op"), str(condition.get("fact"))
        if op == "is_true":
            out[name] = True
        elif op == "is_false":
            out[name] = False
        elif op == "eq":
            out[name] = condition.get("value")
        elif (
            op == "in" and isinstance(condition.get("value"), list) and len(condition["value"]) == 1
        ):
            out[name] = condition["value"][0]
    return out

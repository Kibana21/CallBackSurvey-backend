"""Answer validation (F006 FR-CON-009): a proposed answer is checked against the question's type,
permitted values and limits before anything is recorded. Errors are codes, never the value."""

from __future__ import annotations

from typing import Any

from callbacksurvey.modules.conditions.engine import FactType
from callbacksurvey.modules.surveys.model import CONTROL
from callbacksurvey.modules.surveys.shared import number

CONSENT_VALUES = ("AGREED", "REFUSED", "NOT_AVAILABLE")


def fact_type(expected: dict[str, Any]) -> FactType | None:
    """The type of a question's answer as conditions see it (same mapping as CP-03)."""
    t = expected.get("type")
    values = tuple(str(o["value"]) for o in expected.get("options") or [])
    if t == "YES_NO":
        return FactType("boolean")
    if t == "SINGLE_CHOICE":
        return FactType("enum", enum=values)
    if t == "MULTI_SELECT":
        return FactType("array", item=FactType("enum", enum=values, optional=False))
    if t == "NUMBER":
        return FactType("decimal" if expected.get("number_kind") == "DECIMAL" else "integer")
    if t == "FREE_TEXT":
        return FactType("string")
    return None


def validate(expected: dict[str, Any], value: Any) -> tuple[Any, str | None]:
    """(normalised value, None) or (None, error code)."""
    t = expected.get("type")
    options = [str(o["value"]) for o in expected.get("options") or []]
    if t == "YES_NO":
        return (value, None) if isinstance(value, bool) else (None, "type")
    if t in ("SINGLE_CHOICE", "CONSENT"):
        if not isinstance(value, str):
            return None, "type"
        return (value, None) if value in options else (None, "enum")
    if t == "MULTI_SELECT":
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            return None, "type"
        if len(set(value)) != len(value):
            return None, "unique_items"
        if any(v not in options for v in value):
            return None, "enum"
        if len(value) < int(expected.get("min_selected") or 0):
            return None, "min_items"
        if len(value) > int(expected.get("max_selected") or len(options)):
            return None, "max_items"
        return [o for o in options if o in value], None  # authored order: one stored form
    if t == "NUMBER":
        if isinstance(value, bool) or not isinstance(value, int | str):
            return None, "type"
        parsed = number(value)
        if parsed is None or not parsed.is_finite():
            return None, "type"
        if expected.get("number_kind") != "DECIMAL":
            if parsed != parsed.to_integral_value():
                return None, "type"
            normalised: Any = int(parsed)
        else:
            normalised = str(parsed)  # decimals are strings (ADR-017)
        low, high = number(expected.get("minimum")), number(expected.get("maximum"))
        if low is not None and parsed < low:
            return None, "minimum"
        if high is not None and parsed > high:
            return None, "maximum"
        return normalised, None
    if t == "FREE_TEXT":
        if not isinstance(value, str):
            return None, "type"
        text = CONTROL.sub("", value).strip()
        if not text:
            return None, "min_length"
        if len(text) > int(expected.get("max_length") or 2000):
            return None, "max_length"
        return text, None
    return None, "type"

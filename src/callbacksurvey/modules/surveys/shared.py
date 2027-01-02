"""Rules shared by the survey preview and the conversation engine (CP-04 decision D4-03).

One implementation of each: whether a value fits a question's answer type, how a customer field
is formatted in wording, how an answer is compared with the value on file (in the server only),
and whether an answer is one the author marked as a concern. Moved unchanged from `preview.py`,
which imports them from here; nothing in this module reads a database or knows a program.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from callbacksurvey.modules.conditions.engine import ABSENT, FactType

STATUS_KEYS = ("DECLINED", "UNCLEAR")


def answer_ok(step: dict[str, Any], value: Any) -> bool:
    if isinstance(value, dict):
        return set(value) == {"status"} and value["status"] in STATUS_KEYS
    t = step.get("type")
    options = {o.get("value") for o in step.get("options", []) or [] if isinstance(o, dict)}
    if t == "YES_NO":
        return isinstance(value, bool)
    if t == "SINGLE_CHOICE":
        return isinstance(value, str) and value in options
    if t == "MULTI_SELECT":
        return isinstance(value, list) and all(isinstance(v, str) and v in options for v in value)
    if t == "NUMBER":
        if isinstance(value, bool):
            return False
        if step.get("number_kind") == "INTEGER":
            return isinstance(value, int)
        return number(value) is not None
    return isinstance(value, str) and len(value) <= int(step.get("max_length") or 2000)


def number(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | str):
        return None
    try:
        return Decimal(value)
    except (InvalidOperation, ValueError):
        return None


def format_value(value: Any, t: FactType, formatter: str | None) -> str:
    if formatter in ("date_long", "date_short") and isinstance(value, str):
        try:
            d = (
                date.fromisoformat(value)
                if t.kind == "date"
                else datetime.fromisoformat(value.replace("Z", "+00:00")).date()
            )
        except ValueError:
            return value
        return (
            f"{d.day} {d:%B} {d.year}"
            if formatter == "date_long"
            else f"{d.day:02d}/{d.month:02d}/{d.year}"
        )
    if formatter == "amount":
        amount = number(value)
        return f"{amount:,.2f}" if amount is not None else str(value)
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def matches(expected: dict[str, Any], answer: Any, on_file: Any) -> str:
    """Server-side comparison of a sample answer with the value on file (never revealed)."""
    if on_file is ABSENT or on_file is None or isinstance(answer, dict) or answer is None:
        return "NOT_COMPARED"
    match = expected.get("match")
    if match == "CASE_INSENSITIVE":
        return (
            "MATCHED"
            if str(answer).strip().casefold() == str(on_file).strip().casefold()
            else "MISMATCHED"
        )
    if match == "NUMERIC_TOLERANCE":
        a, b, tol = number(answer), number(on_file), number(expected.get("tolerance") or "0")
        if a is None or b is None or tol is None:
            return "NOT_COMPARED"
        return "MATCHED" if abs(a - b) <= tol else "MISMATCHED"
    return "MATCHED" if str(answer).strip() == str(on_file).strip() else "MISMATCHED"


def flagged(step: dict[str, Any], answer: Any) -> bool:
    """True when the sample answer is one the author marked as a concern or red flag."""
    bad = ("CONCERN", "RED_FLAG")
    if step.get("type") == "YES_NO":
        return step.get("yes_candidate_flag" if answer is True else "no_candidate_flag") in bad
    chosen = answer if isinstance(answer, list) else [answer]
    return any(
        isinstance(o, dict) and o.get("value") in chosen and o.get("candidate_flag") in bad
        for o in step.get("options", []) or []
    )

"""The provisional tool surface (conversation-tools.v1; cp04-api-and-tool-contracts.md §3).

Eight tools. This module only checks the shape of a call: known tool, known members, types and
limits. Everything about the conversation (current state, turn, permission, the answer itself)
is decided by the engine. States are named by opaque alias; a canonical state id is refused."""

from __future__ import annotations

import re
from typing import Any

ALIAS = re.compile(r"^s[0-9]{3}$")
CALL_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
TOKEN = re.compile(r"^[A-Za-z0-9-]{1,64}$")
MUTATING = frozenset(
    {
        "submit_answer",
        "request_clarification",
        "request_callback",
        "record_opt_out",
        "request_human_handoff",
        "report_conversation_event",
        "request_completion",
    }
)
# tool -> member -> (required, check)
_BOOL = ("bool", None)
SPEC: dict[str, dict[str, tuple[bool, tuple[str, Any]]]] = {
    "get_conversation_state": {},
    "submit_answer": {
        "state_id": (True, ("alias", None)),
        "status": (True, ("enum", ("ANSWERED", "DECLINED"))),
        "value": (False, ("value", None)),
        "confidence": (False, ("enum", ("HIGH", "LOW"))),
        "customer_confirmed": (False, _BOOL),
        "correction": (False, _BOOL),
        "evidence_refs": (False, ("refs", None)),
    },
    "request_clarification": {
        "state_id": (True, ("alias", None)),
        "reason": (True, ("enum", ("UNCLEAR", "FILLER", "OFF_TOPIC", "NO_RESPONSE"))),
    },
    "request_callback": {"preferred_time_text": (False, ("text", 200))},
    "record_opt_out": {},
    "request_human_handoff": {
        "reason": (True, ("enum", ("CUSTOMER_REQUEST", "CANNOT_ASSIST", "DISTRESS_OR_COMPLAINT")))
    },
    "report_conversation_event": {
        "event": (
            True,
            ("enum", ("WRONG_NUMBER", "NOT_AVAILABLE", "CUSTOMER_REFUSED", "UNSUPPORTED_LANGUAGE")),
        )
    },
    "request_completion": {},
}


def _ok(kind: str, arg: Any, value: Any) -> str | None:
    if kind == "alias":
        return None if isinstance(value, str) and ALIAS.match(value) else "pattern"
    if kind == "enum":
        return None if isinstance(value, str) and value in arg else "enum"
    if kind == "bool":
        return None if isinstance(value, bool) else "type"
    if kind == "text":
        if not isinstance(value, str):
            return "type"
        return None if len(value) <= arg else "max_length"
    if kind == "refs":
        ok = (
            isinstance(value, list)
            and len(value) <= 10
            and all(isinstance(v, str) and len(v) <= 128 for v in value)
        )
        return None if ok else "type"
    # an answer value: its fit to the question is the engine's decision; here only its size
    if isinstance(value, bool | int):
        return None
    if isinstance(value, str):
        return None if len(value) <= 4000 else "max_length"
    if isinstance(value, list):
        ok = len(value) <= 20 and all(isinstance(v, str) and len(v) <= 64 for v in value)
        return None if ok else "type"
    return "type"


def check(tool: str, call_id: Any, turn_token: Any, args: Any) -> list[dict[str, str]]:
    """Errors (pointer, code) for a call whose shape is wrong; empty when it may be evaluated."""
    if tool not in SPEC:
        return [{"pointer": "/tool", "code": "enum"}]
    errors: list[dict[str, str]] = []
    if not isinstance(call_id, str) or not CALL_ID.match(call_id):
        errors.append({"pointer": "/call_id", "code": "pattern"})
    if tool in MUTATING and (not isinstance(turn_token, str) or not TOKEN.match(turn_token)):
        errors.append({"pointer": "/turn_token", "code": "pattern"})
    if not isinstance(args, dict):
        return [*errors, {"pointer": "", "code": "type"}]
    spec = SPEC[tool]
    for key in args:
        if key not in spec:
            errors.append({"pointer": f"/{key}"[:200], "code": "unknown_field"})
    for key, (required, (kind, arg)) in spec.items():
        if key not in args:
            if required:
                errors.append({"pointer": f"/{key}", "code": "required"})
            continue
        code = _ok(kind, arg, args[key])
        if code:
            errors.append({"pointer": f"/{key}", "code": code})
    return errors

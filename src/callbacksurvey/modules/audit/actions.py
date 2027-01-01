"""CP-01 audit action catalogue and minimal, PII-free details schemas (audit-integrity §7)."""

from __future__ import annotations

import re
from typing import Any

ACTIONS: dict[str, frozenset[str]] = {
    "auth.token_rejected": frozenset({"reason", "sampled"}),
    "access.denied": frozenset({"permission", "method", "route", "reason"}),
    "access.role_assignment.created": frozenset(
        {"assignment_id", "role_code", "principal_type", "scope", "bootstrap"}
    ),
    "access.role_assignment.revoked": frozenset({"assignment_id", "role_code", "row_version"}),
    "access.sod_violation_rejected": frozenset({"rule", "role_code", "principal_type"}),
    "audit.queried": frozenset({"filters", "limit", "has_cursor"}),
    "audit.verified": frozenset(
        {
            "verification_id",
            "chain_id",
            "status",
            "from_sequence",
            "to_sequence",
            "checked_count",
            "first_broken_sequence",
            "failure_reason",
        }
    ),
    "organisation.bootstrapped": frozenset({"organisation_code"}),
    # CP-02 (audit-integrity.md §7 CP-02 additions). Ids and controlled codes only.
    "source.registered": frozenset(
        {"source_id", "source_code", "source_type", "reason_code", "program_grants"}
    ),
    "source.program_grants_changed": frozenset(
        {"source_id", "source_code", "reason_code", "program_grants", "row_version"}
    ),
    "source.status_changed": frozenset(
        {"source_id", "source_code", "reason_code", "active", "row_version"}
    ),
    "intake.request_accepted": frozenset(
        {"request_id", "case_id", "program_code", "market_code", "initial_status", "channel"}
    ),
    "intake.request_replayed": frozenset({"request_id", "case_id", "channel"}),
    "intake.request_conflict": frozenset({"request_id", "channel"}),
    "case.cancelled": frozenset({"case_id", "reason_code", "row_version"}),
    "case.cancel_requested": frozenset({"case_id", "reason_code", "row_version"}),
    "case.context_viewed": frozenset({"case_id", "field_pointers"}),
}
ACTOR_TYPES = frozenset({"STAFF", "SOURCE", "SYSTEM", "ANONYMOUS"})
OUTCOMES = frozenset({"SUCCEEDED", "DENIED", "FAILED"})
_PII_KEY = re.compile(r"(?i)email|name|phone|token|secret|password|cookie|dob|address|claims")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}")
_MAX_STR = 256


class AuditDetailsError(ValueError):
    pass


def _check_value(path: str, value: Any, depth: int = 0) -> None:
    if depth > 3:
        raise AuditDetailsError(f"{path}: nesting too deep")
    if value is None or isinstance(value, bool | int):
        return
    if isinstance(value, float):
        raise AuditDetailsError(f"{path}: floats are not permitted (canonical hashing)")
    if isinstance(value, str):
        if len(value) > _MAX_STR or _EMAIL.search(value):
            raise AuditDetailsError(f"{path}: value not permitted in audit details")
        return
    if isinstance(value, list):
        for i, v in enumerate(value):
            _check_value(f"{path}[{i}]", v, depth + 1)
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str) or _PII_KEY.search(k):
                raise AuditDetailsError(f"{path}.{k}: key not permitted")
            _check_value(f"{path}.{k}", v, depth + 1)
        return
    raise AuditDetailsError(f"{path}: unsupported type")


def validate_details(action: str, details: dict[str, Any]) -> None:
    allowed = ACTIONS.get(action)
    if allowed is None:
        raise AuditDetailsError(f"unknown audit action {action}")
    extra = set(details) - allowed
    if extra:
        raise AuditDetailsError(f"keys not allowed for {action}: {sorted(extra)}")
    _check_value("details", details)

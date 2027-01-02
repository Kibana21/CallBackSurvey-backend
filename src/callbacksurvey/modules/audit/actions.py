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
    # CP-04 Milestone 1 (cp04-data-model.md §7). Ids, codes and hashes only; turns are recorded
    # in survey_run_events, not in the audit chain.
    "conversation.run.started": frozenset(
        {
            "run_id",
            "run_kind",
            "case_id",
            "survey_version_id",
            "program_version_id",
            "snapshot_hash",
            "delivery_mode",
            "requested_delivery_mode",
        }
    ),
    # CP-04 Milestone 2: audited protected reads (cp04-data-model.md §7)
    "conversation.run.viewed_protected": frozenset({"run_id", "view"}),
    "conversation.snapshot.exported": frozenset(
        {"survey_version_id", "program_version_id", "snapshot_hash", "format"}
    ),
    "conversation.context.viewed": frozenset(
        {"run_id", "delivery_mode", "kind", "format", "context_hash"}
    ),
    "conversation.run.ended": frozenset(
        {"run_id", "run_kind", "status", "conversation_disposition", "end_reason"}
    ),
    # CP-03 (audit-integrity.md §7 CP-03 additions). Ids, codes and hashes only.
    "config.artefact.created": frozenset({"artefact_type", "artefact_id", "code", "market_code"}),
    **{
        f"config.version.{verb}": frozenset(
            {
                "artefact_type",
                "code",
                "market_code",
                "version_id",
                "version_no",
                "row_version",
                "content_hash",
                "from_state",
                "to_state",
                "review_id",
                "bundle_id",
                "reason_code",
                "based_on_version_id",
                "related_version_id",
            }
        )
        for verb in (
            "created",
            "saved",
            "discarded",
            "submitted",
            "approved",
            "rejected",
            "submission_cancelled",
            "published",
            "superseded",
            "retired",
            "hold_placed",
            "hold_released",
            "withdrawn",
        )
    },
    # CP-03 Milestone 3: case assignment commands. Ids, codes and hashes only; never a value.
    **{
        action: frozenset(
            {
                "case_id",
                "decision_id",
                "assignment_id",
                "supersedes_assignment_id",
                "survey_version_id",
                "previous_survey_version_id",
                "assignment_rule_version_id",
                "basis",
                "pending_reason",
                "reason_code",
                "mode",
                "row_version",
            }
        )
        for action in ("case.assigned", "case.reassigned", "case.assignment_reevaluated")
    },
    "case.assignment_detail_viewed": frozenset({"case_id", "decision_id"}),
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

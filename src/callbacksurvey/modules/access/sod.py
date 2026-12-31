"""Separation-of-duty checks at assignment time (access-control-model.md §6)."""

from __future__ import annotations

from collections.abc import Sequence

from callbacksurvey.modules.access.policy import ActiveAssignment, GrantIndex
from callbacksurvey.modules.access.scope import Scope, overlaps

MAKER, CHECKER, ADMIN = "SURVEY_MAKER", "SURVEY_CHECKER", "PLATFORM_ADMIN"


def _sensitive_roles(grants: GrantIndex) -> set[str]:
    return {
        role
        for role, perms in grants.items()
        if any(p.startswith(("evidence.", "review.")) or p == "audit.read" for p in perms)
    }


def check_assignment(
    role_code: str, scope: Scope, existing: Sequence[ActiveAssignment], grants: GrantIndex
) -> str | None:
    """Return the violated rule id, or None."""
    for a in existing:
        pair = {role_code, a.role_code}
        if pair == {MAKER, CHECKER} and overlaps(scope, a.scope):
            return "SOD-001"
    sensitive = _sensitive_roles(grants)
    roles = {a.role_code for a in existing}
    if role_code == ADMIN and roles & sensitive:
        return "SOD-003"
    if role_code in sensitive and ADMIN in roles:
        return "SOD-003"
    return None

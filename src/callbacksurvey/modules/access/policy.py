"""Policy decision engine (access-control-model.md §1-§5). Pure and deterministic."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from callbacksurvey.modules.access.scope import ResourceScope, Scope, contains


@dataclass(frozen=True)
class Grant:
    role_code: str
    permission: str
    scope_level: str  # O | S | T
    staging_only: bool


@dataclass(frozen=True)
class ActiveAssignment:
    assignment_id: uuid.UUID
    role_code: str
    scope: Scope


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str  # granted | no_permission | out_of_scope
    scope_level: str | None = None
    assignment_id: uuid.UUID | None = None


GrantIndex = Mapping[str, Mapping[str, Grant]]  # role -> permission -> grant


def index_grants(grants: Sequence[Grant]) -> dict[str, dict[str, Grant]]:
    out: dict[str, dict[str, Grant]] = {}
    for g in grants:
        out.setdefault(g.role_code, {})[g.permission] = g
    return out


def decide(
    assignments: Sequence[ActiveAssignment],
    grants: GrantIndex,
    permission: str,
    organisation_code: str,
    resource: ResourceScope | None = None,
    object_check: Callable[[ActiveAssignment], bool] | None = None,
) -> Decision:
    candidates = [
        (a, grants[a.role_code][permission])
        for a in assignments
        if permission in grants.get(a.role_code, {})
    ]
    if not candidates:
        return Decision(False, "no_permission")
    target = resource or ResourceScope(organisation_code=organisation_code)
    for a, g in candidates:
        if g.scope_level == "O":
            if a.scope.organisation_code == target.organisation_code:
                return Decision(True, "granted", "O", a.assignment_id)
            continue
        if not contains(a.scope, target):
            continue
        if g.scope_level == "T" and (object_check is None or not object_check(a)):
            continue
        return Decision(True, "granted", g.scope_level, a.assignment_id)
    return Decision(False, "out_of_scope")


def effective_permissions(
    assignments: Sequence[ActiveAssignment], grants: GrantIndex
) -> dict[str, tuple[str, list[Scope]]]:
    """permission -> (broadest scope level, scopes). Breadth order O > S > T."""
    order = {"O": 0, "S": 1, "T": 2}
    out: dict[str, tuple[str, list[Scope]]] = {}
    for a in assignments:
        for perm, g in grants.get(a.role_code, {}).items():
            level, scopes = out.get(perm, (g.scope_level, []))
            if order[g.scope_level] < order[level]:
                level = g.scope_level
            if a.scope not in scopes:
                scopes.append(a.scope)
            out[perm] = (level, scopes)
    return out


def granting_scopes(
    assignments: Sequence[ActiveAssignment],
    grants: GrantIndex,
    permission: str,
    organisation_code: str,
) -> list[Scope] | None:
    """Scopes under which `permission` is granted, for building query predicates.

    Returns None when an organisation-wide (O) grant applies, [] when nothing is granted.
    T-level grants are excluded: they need an object check that list queries cannot make
    (no review-task assignment exists before CP-06).
    """
    out: list[Scope] = []
    for a in assignments:
        g = grants.get(a.role_code, {}).get(permission)
        if g is None or a.scope.organisation_code != organisation_code:
            continue
        if g.scope_level == "O":
            return None
        if g.scope_level == "S":
            out.append(a.scope)
    return out

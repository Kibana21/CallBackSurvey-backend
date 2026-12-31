"""Scope model (access-control-model.md §2). `None` in a dimension means "all"."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

DIMENSIONS = ("market_codes", "program_codes", "source_codes")


@dataclass(frozen=True)
class Scope:
    organisation_code: str
    market_codes: tuple[str, ...] | None = None
    program_codes: tuple[str, ...] | None = None
    source_codes: tuple[str, ...] | None = None

    def digest(self) -> str:
        data = {
            "organisation_code": self.organisation_code,
            **{
                d: sorted(getattr(self, d)) if getattr(self, d) is not None else None
                for d in DIMENSIONS
            },
        }
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class ResourceScope:
    """Attributes of a resource. `required` lists dimensions the resource must carry."""

    organisation_code: str
    market_code: str | None = None
    program_code: str | None = None
    source_code: str | None = None
    required: tuple[str, ...] = ()


def overlaps(a: Scope, b: Scope) -> bool:
    if a.organisation_code != b.organisation_code:
        return False
    for d in DIMENSIONS:
        x, y = getattr(a, d), getattr(b, d)
        if x is not None and y is not None and not set(x) & set(y):
            return False
    return True


def contains(scope: Scope, resource: ResourceScope) -> bool:
    """True when the resource lies inside the scope. Missing required attributes => False."""
    if scope.organisation_code != resource.organisation_code:
        return False
    pairs = (
        ("market_codes", "market_code"),
        ("program_codes", "program_code"),
        ("source_codes", "source_code"),
    )
    for dim, attr in pairs:
        value = getattr(resource, attr)
        if attr in resource.required and value is None:
            return False  # never "match all" for a missing attribute
        allowed = getattr(scope, dim)
        if value is not None and allowed is not None and value not in allowed:
            return False
    return True

"""Credential classification — fails closed (AC-F001-004; access-control-model.md §8).

STAFF  : client (azp/client_id) is a configured staff client, has no machine scope and is not
         bound to a registered source.
MACHINE: client is bound to a registered source (`bound_source_id` supplied by the caller after a
         per-request registry lookup), and is not also a configured staff client.
Anything else (unknown client, missing client, or contradictory signals) is UNRECOGNISED and is
treated as unauthenticated — never as staff.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class CredentialKind(StrEnum):
    STAFF = "STAFF"
    MACHINE = "MACHINE"
    UNRECOGNISED = "UNRECOGNISED"


@dataclass(frozen=True)
class Classification:
    kind: CredentialKind
    client_id: str | None
    source_id: uuid.UUID | None = None


def scopes_of(claims: dict[str, Any]) -> set[str]:
    raw = claims.get("scope", "")
    if isinstance(raw, list):
        return {str(s) for s in raw}
    return set(str(raw).split())


def client_of(claims: dict[str, Any]) -> str | None:
    """The OAuth client the token was issued to, or None if absent or contradictory."""
    azp, cid = claims.get("azp"), claims.get("client_id")
    if azp is not None and cid is not None and azp != cid:
        return None
    client = azp if azp is not None else cid
    return client if isinstance(client, str) and client else None


def classify(
    claims: dict[str, Any], staff_clients: list[str], bound_source_id: uuid.UUID | None
) -> Classification:
    client = client_of(claims)
    if client is None:
        return Classification(CredentialKind.UNRECOGNISED, None)
    is_staff_client = client in staff_clients
    if bound_source_id is not None:
        if is_staff_client:  # contradictory configuration: never trust either way
            return Classification(CredentialKind.UNRECOGNISED, client)
        return Classification(CredentialKind.MACHINE, client, bound_source_id)
    has_machine_scope = any(s.startswith("callbacks.") for s in scopes_of(claims))
    if is_staff_client and not has_machine_scope:
        return Classification(CredentialKind.STAFF, client)
    return Classification(CredentialKind.UNRECOGNISED, client)

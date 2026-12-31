"""Credential classification — fails closed (AC-F001-004; owner clarification).

STAFF  : client (azp/client_id) is a configured staff client AND no machine scope.
MACHINE: client is a configured machine client (mapped to a synthetic source until CP-02).
Anything else (unknown client, missing client, or contradictory signals) is UNRECOGNISED and is
treated as unauthenticated — never as staff.
"""

from __future__ import annotations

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
    source_code: str | None = None


def _scopes(claims: dict[str, Any]) -> set[str]:
    raw = claims.get("scope", "")
    if isinstance(raw, list):
        return {str(s) for s in raw}
    return set(str(raw).split())


def classify(
    claims: dict[str, Any], staff_clients: list[str], machine_clients: dict[str, str]
) -> Classification:
    azp, cid = claims.get("azp"), claims.get("client_id")
    if azp is not None and cid is not None and azp != cid:
        return Classification(CredentialKind.UNRECOGNISED, None)  # contradictory
    client = azp if azp is not None else cid
    if not isinstance(client, str) or not client:
        return Classification(CredentialKind.UNRECOGNISED, None)
    has_machine_scope = any(s.startswith("callbacks.") for s in _scopes(claims))
    if client in machine_clients:
        return Classification(CredentialKind.MACHINE, client, machine_clients[client])
    if client in staff_clients and not has_machine_scope:
        return Classification(CredentialKind.STAFF, client)
    return Classification(CredentialKind.UNRECOGNISED, client)

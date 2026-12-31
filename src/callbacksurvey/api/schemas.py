"""API DTOs matching 04-contracts/openapi.yaml (CP-01). Strict; unknown fields rejected."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

RoleCode = Literal[
    "OPERATIONS_OFFICER",
    "SURVEY_MAKER",
    "SURVEY_CHECKER",
    "COMPLIANCE_REVIEWER",
    "SUPERVISOR",
    "PLATFORM_ADMIN",
    "AUDITOR",
]
ScopeLevel = Literal["O", "S", "T"]
Code = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")]
Market = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScopeDto(Strict):
    organisation_code: Code
    market_codes: Annotated[list[Market], Field(min_length=1)] | None
    program_codes: Annotated[list[Code], Field(min_length=1)] | None
    source_codes: Annotated[list[Code], Field(min_length=1)] | None


class RoleAssignmentCreate(Strict):
    principal_type: Literal["USER", "GROUP"]
    principal_ref: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    role_code: RoleCode
    scope: ScopeDto
    reason: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    expires_at: datetime | None


class RevokeCommand(Strict):
    reason: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    expected_row_version: Annotated[int, Field(ge=0)]


class RoleAssignmentDto(Strict):
    assignment_id: uuid.UUID
    principal_type: Literal["USER", "GROUP"]
    principal_ref: str
    role_code: RoleCode
    scope: ScopeDto
    status: Literal["ACTIVE", "REVOKED", "EXPIRED"]
    granted_by: str
    granted_at: datetime
    expires_at: datetime | None
    revoked_by: str | None
    revoked_at: datetime | None
    row_version: int


class RoleAssignmentPage(Strict):
    items: list[RoleAssignmentDto]
    next_cursor: str | None


class EffectivePermission(Strict):
    permission: str
    scope_level: ScopeLevel
    scopes: list[ScopeDto]


class PrincipalDto(Strict):
    principal_id: uuid.UUID
    principal_type: Literal["STAFF"]
    organisation_code: str
    display_name: str | None
    auth_mode: Literal["OIDC", "SYNTHETIC"]
    role_assignments: list[RoleAssignmentDto]
    effective_permissions: list[EffectivePermission]


class PermissionItem(Strict):
    code: str
    description: str
    enforced_from_checkpoint: str


class PermissionList(Strict):
    items: list[PermissionItem]


class GrantDto(Strict):
    permission: str
    scope_level: ScopeLevel
    staging_only: bool


class RoleDto(Strict):
    code: RoleCode
    description: str
    grants: list[GrantDto]


class SodRuleDto(Strict):
    id: str
    description: str


class RoleCatalogue(Strict):
    roles: list[RoleDto]
    sod_rules: list[SodRuleDto]


class AuditEventDto(Strict):
    audit_event_id: uuid.UUID
    chain_id: str
    sequence: int
    occurred_at: datetime
    actor_type: Literal["STAFF", "SOURCE", "SYSTEM", "ANONYMOUS"]
    actor_ref: str | None
    action: str
    entity_type: str | None
    entity_ref: str | None
    outcome: Literal["SUCCEEDED", "DENIED", "FAILED"]
    correlation_id: str
    details: dict[str, Any]
    hash_version: int
    prev_hash: str
    hash: str


class AuditEventPage(Strict):
    items: list[AuditEventDto]
    next_cursor: str | None


class AuditVerificationRequest(Strict):
    chain_id: Annotated[str, StringConstraints(max_length=128)] | None = None
    from_sequence: Annotated[int, Field(ge=1)] | None = None
    to_sequence: Annotated[int, Field(ge=1)] | None = None


class AuditVerificationResultDto(Strict):
    verification_id: uuid.UUID
    chain_id: str
    status: Literal["VALID", "BROKEN"]
    from_sequence: int
    to_sequence: int
    checked_count: int
    first_broken_sequence: int | None
    failure_reason: (
        Literal[
            "HASH_MISMATCH",
            "SEQUENCE_GAP",
            "PREV_HASH_MISMATCH",
            "HEAD_MISMATCH",
            "CHECKPOINT_MISMATCH",
        ]
        | None
    )
    latest_checkpoint_sequence: int | None
    latest_checkpoint_anchored: bool
    verified_at: datetime

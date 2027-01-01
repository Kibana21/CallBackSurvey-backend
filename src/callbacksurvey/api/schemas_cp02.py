"""CP-02 API DTOs matching 04-contracts/openapi.yaml 0.3.0. Strict; unknown fields rejected."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints, model_validator
from pydantic_core import PydanticCustomError

from callbacksurvey.api.schemas import Strict

Code = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")]
Market = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
ExternalReference = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
]
Phone = Annotated[str, StringConstraints(pattern=r"^\+[1-9][0-9]{7,14}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
CaseStatus = Literal[
    "PENDING_ASSIGNMENT",
    "READY",
    "SCHEDULED",
    "IN_PROGRESS",
    "PENDING_EVALUATION",
    "PENDING_REVIEW",
    "IN_REVIEW",
    "CLOSED",
    "CANCELLED",
]
Classification = Literal["INTERNAL", "CONFIDENTIAL", "PII", "SENSITIVE_PII"]
SourceType = Literal["API", "MANUAL"]
SourceReasonCode = Literal[
    "ONBOARDING", "CONFIGURATION_CHANGE", "OFFBOARDING", "SECURITY_INCIDENT", "SYNTHETIC_TEST_SETUP"
]
CancelReasonCode = Literal[
    "SOURCE_WITHDRAWN",
    "DUPLICATE_REQUEST",
    "DATA_CORRECTION_RESUBMITTED",
    "CUSTOMER_REQUEST",
    "OPERATIONAL_ERROR",
    "SYNTHETIC_TEST_CLEANUP",
    "OTHER",
]
AssignmentReason = Literal[
    "NO_DEFAULT_SURVEY",
    "NO_ACTIVE_SURVEY_VERSION",
    "NO_RULE_MATCHED",
    "RULE_INPUT_UNKNOWN",
    "NO_ACTIVE_RULE_SET",
    "SURVEY_VERSION_ON_HOLD",
    "SURVEY_INCOMPATIBLE_WITH_CASE_PROGRAM",
    "EVALUATION_ERROR",
]
AssignmentBasis = Literal["DEFAULT_SURVEY", "REQUESTED_SURVEY", "RULE_MATCH", "MANUAL_SELECTION"]
AttentionReason = Literal[
    "RETRIES_EXHAUSTED", "CONTACT_POLICY_STOP", "IRRECOVERABLE_ATTEMPT", "EVALUATION_FAILED"
]
Outcome = Literal["PASS", "REVIEW", "ESCALATE", "UNVERIFIABLE"]
RowVersion = Annotated[int, Field(ge=0)]


# --- Sources -----------------------------------------------------------------------------


class ProgramGrantDto(Strict):
    program_code: Code
    market_code: Market


class IdentityBindingDto(Strict):
    issuer: Annotated[str, StringConstraints(min_length=1, max_length=512)]
    client_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]


class SourceDto(Strict):
    source_id: uuid.UUID
    source_code: Code
    source_type: SourceType
    is_synthetic: bool
    active: bool
    identity_binding: IdentityBindingDto | None
    program_grants: list[ProgramGrantDto]
    row_version: RowVersion
    created_at: datetime
    updated_at: datetime


class SourceCreate(Strict):
    source_code: Code
    source_type: SourceType
    is_synthetic: bool
    identity_binding: IdentityBindingDto | None
    program_grants: Annotated[list[ProgramGrantDto], Field(max_length=200)]
    reason_code: SourceReasonCode


class SourcePage(Strict):
    items: list[SourceDto]
    next_cursor: str | None


class SourceProgramGrantsCommand(Strict):
    program_grants: Annotated[list[ProgramGrantDto], Field(max_length=200)]
    reason_code: SourceReasonCode
    expected_row_version: RowVersion


class SourceStatusCommand(Strict):
    active: bool
    reason_code: SourceReasonCode
    expected_row_version: RowVersion


# --- Intake ------------------------------------------------------------------------------


class CallbackRequest(Strict):
    """Generic envelope (ADR-017). Optional fields may be omitted but never sent as null."""

    @model_validator(mode="before")
    @classmethod
    def _no_nulls(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for key in ("survey_code", "phone_number"):
                if key in data and data[key] is None:
                    raise PydanticCustomError("null_not_allowed", "omit the field instead of null")
        return data

    external_reference_id: ExternalReference
    program_code: Code
    market_code: Market
    survey_code: Code | None = None
    phone_number: Phone | None = None
    variables: Annotated[dict[str, Any], Field(min_length=1, max_length=100)]


class ManualCallbackRequest(CallbackRequest):
    source_code: Code


class CallbackReceipt(Strict):
    case_id: uuid.UUID
    external_reference_id: str
    status: CaseStatus
    created_at: datetime


class IntakeProgram(Strict):
    program_code: Code
    market_code: Market
    program_version_id: uuid.UUID
    version_no: int
    title: str
    input_schema_hash: Sha256
    input_schema: dict[str, Any]
    eligible_source_codes: list[Code]


class IntakeProgramList(Strict):
    items: list[IntakeProgram]


# --- Cases -------------------------------------------------------------------------------


class CaseAssignmentDto(Strict):
    assignment_id: uuid.UUID
    program_version_id: uuid.UUID
    survey_version_id: uuid.UUID
    survey_code: Code
    assignment_rule_version_id: uuid.UUID
    configuration_hash: Sha256
    basis: AssignmentBasis
    effective_at: datetime


class CancellationDto(Strict):
    state: Literal["REQUESTED", "COMPLETED"]
    reason_code: CancelReasonCode
    requested_at: datetime
    requested_by: str
    completed_at: datetime | None


class ContextFieldDto(Strict):
    pointer: str
    label: str
    classification: Classification
    masked: bool
    value: Any = None


class ContextSummaryDto(Strict):
    program_version_id: uuid.UUID
    input_schema_hash: Sha256
    fields: list[dict[str, Any]]


class CaseSummaryDto(Strict):
    case_id: uuid.UUID
    external_reference_id: str
    source_code: str
    program_code: str
    market_code: str
    status: CaseStatus
    is_synthetic: bool
    assignment_state: Literal["ASSIGNED", "UNRESOLVED"]
    cancel_requested_at: datetime | None
    sla_due_at: datetime | None
    created_at: datetime
    updated_at: datetime


class CasePage(Strict):
    items: list[CaseSummaryDto]
    next_cursor: str | None


class CaseDetailDto(Strict):
    case_id: uuid.UUID
    external_reference_id: str
    source_code: str
    program_code: str
    market_code: str
    program_version_id: uuid.UUID
    status: CaseStatus
    is_synthetic: bool
    created_at: datetime
    updated_at: datetime
    row_version: RowVersion
    assignment: CaseAssignmentDto | None
    assignment_reason: AssignmentReason | None
    has_live_attempt: bool
    cancel_requested_at: datetime | None
    cancellation: CancellationDto | None
    sla_due_at: datetime | None
    attention_reason: AttentionReason | None
    effective_outcome: Outcome | None
    context_summary: ContextSummaryDto


class SourceCaseViewDto(Strict):
    case_id: uuid.UUID
    external_reference_id: str
    program_code: str
    market_code: str
    status: CaseStatus
    created_at: datetime
    updated_at: datetime


class CaseContextDto(Strict):
    case_id: uuid.UUID
    program_version_id: uuid.UUID
    input_schema_hash: Sha256
    received_at: datetime
    phone_number: str | None
    variables: dict[str, Any]
    fields: list[dict[str, Any]]


class CaseTimelineEventDto(Strict):
    event_id: uuid.UUID
    sequence: int
    event_type: str
    occurred_at: datetime
    actor_type: Literal["STAFF", "SOURCE", "SYSTEM"]
    actor_ref: str
    from_status: CaseStatus | None
    to_status: CaseStatus | None
    code: str | None


class CaseTimelinePage(Strict):
    items: list[CaseTimelineEventDto]
    next_cursor: str | None


class CancelCommand(Strict):
    reason_code: CancelReasonCode
    expected_row_version: RowVersion

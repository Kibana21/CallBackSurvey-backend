"""CP-03 API DTOs matching 04-contracts/openapi.yaml 0.4.0 (Milestone 1: programs, rule sets,
governance). Strict; unknown fields rejected. `test_only` is read-only: no request model has it."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints

from callbacksurvey.api.schemas import Strict
from callbacksurvey.api.schemas_cp02 import (
    AssignmentBasis,
    AssignmentReason,
    CaseDetailDto,
    CaseStatus,
    Classification,
    Code,
    Market,
    RowVersion,
    Sha256,
)

Title = Annotated[str, StringConstraints(min_length=1, max_length=120)]
Comment = Annotated[str, StringConstraints(min_length=1, max_length=1000)]
FindingCode = Annotated[str, StringConstraints(pattern=r"^(PRG|SUR|ASN)-[0-9]{3}$")]
ArtefactType = Literal[
    "PROGRAM", "QUESTION_MODULE", "CONVERSATION_PROFILE", "SURVEY", "ASSIGNMENT_RULE_SET"
]
VersionState = Literal[
    "DRAFT",
    "STAGING",
    "PENDING_APPROVAL",
    "APPROVED",
    "ACTIVE",
    "SUPERSEDED",
    "REJECTED",
    "WITHDRAWN",
    "ARCHIVED",
]
ReviewDecision = Literal["PENDING", "APPROVED", "REJECTED", "CANCELLED"]
RetireReasonCode = Literal["REPLACED", "NO_LONGER_USED", "SYNTHETIC_TEST_CLEANUP"]


# --- requests ------------------------------------------------------------------------------


class ProgramCreate(Strict):
    program_code: Code
    market_code: Market
    title: Title


class ProgramVersionDraftCreate(Strict):
    based_on_version_id: uuid.UUID | None
    carry_forward_rules: bool


class VersionDraftCreate(Strict):
    based_on_version_id: uuid.UUID | None


class ProgramVersionDraftUpdate(Strict):
    expected_row_version: RowVersion
    input_schema: dict[str, Any]
    program_document: dict[str, Any]
    manual_intake_allowed: bool


class RuleSetVersionDraftUpdate(Strict):
    expected_row_version: RowVersion
    rule_document: dict[str, Any]
    test_scenarios: Annotated[list[dict[str, Any]], Field(max_length=200)]


class FindingRef(Strict):
    code: FindingCode
    pointer: Annotated[str, StringConstraints(max_length=512)]


class SubmitCommand(Strict):
    expected_row_version: RowVersion
    change_note: Comment
    acknowledged_warnings: Annotated[list[FindingRef], Field(max_length=200)]


class CommentCommand(Strict):
    expected_row_version: RowVersion
    comment: Comment


class VersionCommand(Strict):
    expected_row_version: RowVersion


class ApproveCommand(Strict):
    expected_row_version: RowVersion
    expected_content_hash: Sha256
    comment: Comment | None = None


class RetireCommand(Strict):
    expected_row_version: RowVersion
    reason_code: RetireReasonCode


# --- responses -----------------------------------------------------------------------------


class VersionRef(Strict):
    version_id: uuid.UUID
    version_no: int
    state: VersionState


class ProgramDto(Strict):
    program_id: uuid.UUID
    program_code: Code
    market_code: Market
    title: Title
    test_only: bool
    active_version: VersionRef | None
    draft_version: VersionRef | None
    candidate_version: VersionRef | None
    created_at: datetime


class ProgramPage(Strict):
    items: list[ProgramDto]
    next_cursor: str | None


class VersionSummary(Strict):
    version_id: uuid.UUID
    artefact_type: ArtefactType
    version_no: int
    state: VersionState
    test_only: bool
    row_version: int
    content_hash: str | None
    based_on_version_id: uuid.UUID | None
    change_note: str | None
    authors: list[str]
    current_review_id: uuid.UUID | None
    created_at: datetime
    created_by: str
    updated_at: datetime
    updated_by: str
    frozen_at: datetime | None
    activated_at: datetime | None
    superseded_at: datetime | None


class VersionSummaryPage(Strict):
    items: list[VersionSummary]
    next_cursor: str | None


class ProgramVersionDetail(VersionSummary):
    program_id: uuid.UUID
    program_code: Code
    market_code: Market
    manual_intake_allowed: bool
    input_schema: dict[str, Any]
    input_schema_hash: str | None
    classification_map: dict[str, Classification]
    program_document: dict[str, Any]
    bundled_rule_set: VersionRef | None


class RuleSetVersionDetail(VersionSummary):
    program_version_id: uuid.UUID
    program_code: Code
    market_code: Market
    rule_schema_version: Literal[1, 2]
    rule_document: dict[str, Any]
    test_scenarios: list[dict[str, Any]]
    bundled_with_program_version: bool


class ValidationReport(Strict):
    version_id: uuid.UUID
    artefact_type: ArtefactType
    row_version: int
    linter_version: str
    generated_at: datetime
    error_count: int
    warning_count: int
    info_count: int
    submittable: bool
    findings: list[dict[str, Any]]
    path_summary: dict[str, Any] | None
    scenario_results: list[dict[str, Any]]
    survey_options: list[dict[str, Any]] | None = None


class LifecycleEvent(Strict):
    event_id: uuid.UUID
    artefact_type: ArtefactType
    version_id: uuid.UUID
    command: str
    from_state: VersionState | None
    to_state: VersionState
    version_no: int
    actor_ref: str
    occurred_at: datetime
    comment: str | None
    reason_code: str | None
    content_hash: str | None
    correlation_id: str


class LifecycleEventPage(Strict):
    items: list[LifecycleEvent]
    next_cursor: str | None


class VersionDiff(Strict):
    artefact_type: ArtefactType
    version_id: uuid.UUID
    against_version_id: uuid.UUID | None
    content_hash: str | None
    against_content_hash: str | None
    summary: dict[str, int]
    entries: list[dict[str, Any]]
    truncated: bool


class ConfigurationReviewSummary(Strict):
    review_id: uuid.UUID
    artefact_type: ArtefactType
    code: Code
    market_code: Market
    title: Title
    version_id: uuid.UUID
    version_no: int
    state: VersionState
    content_hash: str
    change_note: str
    submitted_by: str
    submitted_at: datetime
    decision: ReviewDecision
    decided_by: str | None
    decided_at: datetime | None
    decision_comment: str | None
    can_decide: bool


class ConfigurationReviewPage(Strict):
    items: list[ConfigurationReviewSummary]
    next_cursor: str | None


class BundleMember(Strict):
    artefact_type: ArtefactType
    code: Code
    version_id: uuid.UUID
    version_no: int
    state: VersionState
    content_hash: str


class ConfigurationReviewDto(ConfigurationReviewSummary):
    bundle: list[BundleMember]
    evidence: dict[str, Any]
    bundle_evidence: list[dict[str, Any]]


# --- Milestone 2: library modules, conversation styles, surveys -----------------------------

ModuleKind = Literal["OPENING", "IDENTITY", "STANDARD", "CONCLUSION"]
Language = Annotated[str, StringConstraints(pattern=r"^[a-z]{2}$")]


class ModuleCreate(Strict):
    module_code: Code
    market_code: Market
    title: Title
    kind: ModuleKind


class ConversationProfileCreate(Strict):
    profile_code: Code
    market_code: Market
    title: Title


class SurveyCreate(Strict):
    survey_code: Code
    market_code: Market
    title: Title


class ModuleVersionDraftUpdate(Strict):
    expected_row_version: RowVersion
    definition_document: dict[str, Any]
    reference_program_version_id: uuid.UUID | None


class ConversationProfileVersionDraftUpdate(Strict):
    expected_row_version: RowVersion
    definition_document: dict[str, Any]


class SurveyVersionDraftUpdate(Strict):
    expected_row_version: RowVersion
    title: Title
    definition_document: dict[str, Any]
    reference_program_version_id: uuid.UUID | None


class SurveyPreviewRequest(Strict):
    program_version_id: uuid.UUID
    language: Language
    sample_variables: dict[str, Any]
    sample_answers: Annotated[dict[str, Any], Field(max_length=500)]
    identity_gate: Literal["PASSED", "FAILED"] | None = None
    identity_failed_attempts: Annotated[int, Field(ge=0, le=3)] = 0
    customer_event: (
        Literal[
            "NOT_AVAILABLE",
            "CONSENT_REFUSED",
            "WRONG_NUMBER",
            "CALLBACK_REQUEST",
            "REFUSAL",
            "OPT_OUT",
            "HUMAN_HANDOFF",
        ]
        | None
    ) = None
    customer_event_at: Annotated[str, Field(max_length=200)] | None = None


class ArtefactDto(Strict):
    market_code: Market
    title: Title
    test_only: bool
    active_version: VersionRef | None
    draft_version: VersionRef | None
    candidate_version: VersionRef | None
    created_at: datetime


class ModuleDto(ArtefactDto):
    module_id: uuid.UUID
    module_code: Code
    kind: ModuleKind


class ModulePage(Strict):
    items: list[ModuleDto]
    next_cursor: str | None


class ConversationProfileDto(ArtefactDto):
    profile_id: uuid.UUID
    profile_code: Code


class ConversationProfilePage(Strict):
    items: list[ConversationProfileDto]
    next_cursor: str | None


class SurveyDto(ArtefactDto):
    survey_id: uuid.UUID
    survey_code: Code


class SurveyPage(Strict):
    items: list[SurveyDto]
    next_cursor: str | None


class InputContractEntry(Strict):
    fact: str
    type: str
    enum: list[str]
    needs_value: bool


class ModuleVersionDetail(VersionSummary):
    module_id: uuid.UUID
    module_code: Code
    market_code: Market
    kind: ModuleKind
    definition_document: dict[str, Any]
    input_contract: list[InputContractEntry]
    reference_program_version_id: uuid.UUID | None


class ConversationProfileVersionDetail(VersionSummary):
    profile_id: uuid.UUID
    profile_code: Code
    market_code: Market
    definition_document: dict[str, Any]


class SurveyVersionDetail(VersionSummary):
    availability: Literal["AVAILABLE", "ON_HOLD", "WITHDRAWN"]
    hold: dict[str, Any] | None
    survey_id: uuid.UUID
    survey_code: Code
    market_code: Market
    title: Title
    document_form: Literal["AUTHORING", "RESOLVED"]
    definition_document: dict[str, Any]
    definition_hash: str | None
    executable: bool
    input_contract: list[InputContractEntry]
    dependencies: list[dict[str, Any]]
    reference_program_version_id: uuid.UUID | None


class SurveyUsagePage(Strict):
    items: list[dict[str, Any]]
    next_cursor: str | None


class SurveyGraph(Strict):
    survey_version_id: uuid.UUID
    row_version: int
    compiler_version: str
    stored: bool
    start_node_id: str
    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]]
    path_summary: dict[str, int]


class SurveyPreview(Strict):
    survey_version_id: uuid.UUID
    row_version: int
    language: Language
    turns: list[dict[str, Any]]
    skipped: list[dict[str, Any]]
    ended_at: str
    awaiting_step_key: str | None
    completion: Literal["COMPLETED", "ENDED_EARLY", "IN_PROGRESS"]
    conversation_disposition: str | None
    mandatory_not_asked: list[str]


# --- Milestone 3: survey selection, decisions, holds ------------------------------------------

HoldReasonCode = Literal[
    "INCORRECT_CONTENT", "DEFECT_FOUND", "COMPLIANCE_WITHDRAWAL", "SYNTHETIC_TEST"
]
AssignmentChangeReasonCode = Literal[
    "RULES_PUBLISHED",
    "SURVEY_PUBLISHED",
    "INCORRECT_ASSIGNMENT",
    "SURVEY_VERSION_WITHDRAWN",
    "OPERATIONAL_DECISION",
    "SYNTHETIC_TEST_SETUP",
]
Availability = Literal["AVAILABLE", "ON_HOLD", "WITHDRAWN"]
RuleResult = Literal[
    "MATCHED", "NOT_MATCHED", "UNKNOWN_BLOCKED", "UNKNOWN_SKIPPED", "DISABLED", "NOT_EVALUATED"
]
TriState = Literal["TRUE", "FALSE", "UNKNOWN"]
Applicability = Literal[
    "ALWAYS", "APPLIES", "DOES_NOT_APPLY", "DEPENDS_ON_ANSWERS", "INFORMATION_MISSING"
]


class HoldCommand(Strict):
    reason_code: HoldReasonCode
    comment: Comment


class HoldReleaseCommand(Strict):
    comment: Comment


class WithdrawCommand(Strict):
    expected_row_version: RowVersion
    reason_code: HoldReasonCode
    comment: Comment


class AffectedCaseDto(Strict):
    case_id: uuid.UUID
    status: CaseStatus
    program_code: Code
    market_code: Market
    assignment_id: uuid.UUID
    assigned_at: datetime
    has_attempt: bool


class AffectedCasePage(Strict):
    items: list[AffectedCaseDto]
    next_cursor: str | None


class AssignmentSimulationRequest(Strict):
    program_version_id: uuid.UUID
    rule_set_version_id: uuid.UUID
    variables: Annotated[dict[str, Any], Field(min_length=1, max_length=100)]
    requested_survey_code: Code | None = None


class DecisionOutcomeDto(Strict):
    kind: Literal["ASSIGNED", "PENDING", "REQUEST_REJECTED"]
    basis: AssignmentBasis | None
    survey_code: Code | None
    survey_title: str | None = None
    survey_version_id: uuid.UUID | None
    survey_version_no: int | None
    pending_reason: AssignmentReason | None
    step: Literal[
        "RULE_SET", "EXPLICIT_REQUEST", "RULES", "DEFAULT", "TARGET_CHECK", "MANUAL", "FAILURE"
    ]


class DerivedFactValueDto(Strict):
    name: str
    title: str | None = None
    classification: Classification
    value: str
    matched_row: int | None


class ConditionResultDto(Strict):
    pointer: str
    fact: str
    op: str
    value: Any = None
    result: TriState
    actual_value: Any = None


class RuleSummaryDto(Strict):
    rule_id: str
    name: str
    priority: int
    result: RuleResult
    survey_code: Code
    winner: bool
    missing_fields: list[str]


class RuleDetailDto(RuleSummaryDto):
    condition_result: TriState | None
    conditions: list[dict[str, Any]]


class SimulatedRuleDto(RuleDetailDto):
    also_matches: bool


class ExpectedSectionDto(Strict):
    alias: str
    title: str
    kind: ModuleKind
    module_code: str | None
    applicability: Applicability


class AssignmentSimulationResult(Strict):
    trigger: Literal["SIMULATION"]
    evaluated_at: datetime
    program_version_id: uuid.UUID
    rule_set_version_id: uuid.UUID
    rule_set_version_no: int
    rule_set_state: VersionState
    requested_survey_code: Code | None
    derived_facts: list[DerivedFactValueDto]
    rules: list[SimulatedRuleDto]
    outcome: DecisionOutcomeDto
    missing_fields: list[str]
    would_remain_pending: bool
    expected_sections: list[ExpectedSectionDto]


class CaseAssignmentCommand(Strict):
    mode: Literal["REEVALUATE", "SELECT_SURVEY"]
    survey_code: Code | None = None
    reason_code: AssignmentChangeReasonCode
    expected_row_version: RowVersion


class AssignmentDecisionSummaryDto(Strict):
    decision_id: uuid.UUID
    case_id: uuid.UUID
    sequence: int
    trigger: Literal["INTAKE", "REEVALUATION", "MANUAL_SELECTION"]
    evaluated_at: datetime
    program_version_id: uuid.UUID
    rule_set_version_id: uuid.UUID | None
    rule_set_version_no: int | None
    assignment_id: uuid.UUID | None
    actor_type: Literal["STAFF", "SOURCE", "SYSTEM"]
    actor_ref: str | None
    reason_code: AssignmentChangeReasonCode | None
    outcome: DecisionOutcomeDto
    rules: list[RuleSummaryDto]


class AssignmentDecisionDetailDto(AssignmentDecisionSummaryDto):
    derived_facts: list[DerivedFactValueDto]
    rules: list[RuleDetailDto]  # type: ignore[assignment]  # the detail form of each rule
    expected_sections: list[ExpectedSectionDto]


class SelectableSurveyDto(Strict):
    survey_code: Code
    title: str | None
    selectable: bool


class AssignmentDecisionPage(Strict):
    items: list[AssignmentDecisionSummaryDto]
    next_cursor: str | None
    pinned_survey_version_status: Availability | None
    has_attempt: bool
    selectable_surveys: list[SelectableSurveyDto]


class CaseAssignmentResult(Strict):
    case: CaseDetailDto
    decision: AssignmentDecisionSummaryDto
    pinned_survey_version_status: Availability | None


class PendingReevaluationCommand(Strict):
    reason_code: AssignmentChangeReasonCode
    limit: Annotated[int, Field(ge=1, le=100)] = 50


class PendingReevaluationItem(Strict):
    case_id: uuid.UUID
    decision_id: uuid.UUID | None
    outcome: Literal["ASSIGNED", "PENDING", "SKIPPED_CONCURRENT_CHANGE"]
    survey_code: Code | None
    pending_reason: AssignmentReason | None


class PendingReevaluationResult(Strict):
    evaluated: int
    assigned: int
    still_pending: int
    items: list[PendingReevaluationItem]
    more_remaining: bool

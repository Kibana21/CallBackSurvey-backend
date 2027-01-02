"""Conversation runs (cp04-data-model.md): the stored workflow snapshot a run executed, the run,
its append-only events and the append-only revisions of each response.

Clear columns hold identifiers, controlled codes and counters only. Everything a customer said,
the synthetic customer of a test and the arguments of each action are encrypted with the run's
own data key, wrapped by the existing key-encryption key (ADR-018)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from callbacksurvey.core.db import Base

RUN_STATUSES = "'NOT_STARTED', 'IN_PROGRESS', 'COMPLETE', 'INCOMPLETE', 'UNVERIFIABLE'"
DISPOSITIONS = (
    "'NOT_STARTED', 'COMPLETED', 'WRONG_PERSON', 'REFUSED', 'CALLBACK_REQUESTED', "
    "'UNRESPONSIVE', 'IDENTITY_UNVERIFIED', 'UNSUPPORTED_LANGUAGE', 'INCOMPLETE'"
)
MODES = "'STEP_BY_STEP', 'FULL_WORKFLOW', 'HYBRID'"
APPLICABILITY = "'APPLIES', 'DOES_NOT_APPLY', 'UNRESOLVED'"


class ConversationWorkflowSnapshot(Base):
    """One immutable compiled workflow per survey version, program version and compiler."""

    __tablename__ = "conversation_workflow_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "survey_version_id",
            "program_version_id",
            "snapshot_schema_version",
            "compiler_version",
            "definition_hash",
            name="uq_conversation_workflow_snapshots_source",
        ),
        CheckConstraint("source_state IN ('FROZEN', 'DRAFT')", name="source_state"),
        Index("ix_conversation_workflow_snapshots_snapshot_hash", "snapshot_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    survey_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("survey_versions.id"))
    program_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("program_versions.id"))
    snapshot_schema_version: Mapped[int] = mapped_column(SmallInteger)
    compiler_version: Mapped[str] = mapped_column(String(40))
    snapshot_hash: Mapped[str] = mapped_column(String(64))
    definition_hash: Mapped[str] = mapped_column(String(64))
    source_state: Mapped[str] = mapped_column(String(8))
    test_only: Mapped[bool] = mapped_column(Boolean)
    state_count: Mapped[int] = mapped_column(Integer)
    document: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SurveyRun(Base):
    """One execution of a pinned survey version, from the opening to an ending."""

    __tablename__ = "survey_runs"
    __table_args__ = (
        CheckConstraint("run_kind IN ('PLAYGROUND', 'ATTEMPT')", name="run_kind"),
        CheckConstraint(
            "(run_kind = 'PLAYGROUND' AND case_id IS NULL AND assignment_id IS NULL "
            "AND attempt_id IS NULL AND protected_document IS NOT NULL) OR "
            "(run_kind = 'ATTEMPT' AND case_id IS NOT NULL AND assignment_id IS NOT NULL)",
            name="kind_links",
        ),
        CheckConstraint("channel IN ('TEXT_SIMULATION')", name="channel"),
        CheckConstraint(f"requested_delivery_mode IN ({MODES})", name="requested_delivery_mode"),
        CheckConstraint(f"delivery_mode IN ({MODES})", name="delivery_mode"),
        CheckConstraint(f"status IN ({RUN_STATUSES})", name="status"),
        CheckConstraint(
            f"conversation_disposition IN ({DISPOSITIONS})", name="conversation_disposition"
        ),
        CheckConstraint(
            "verification_status IN ('NOT_REQUIRED', 'NOT_EVALUATED', 'PASSED', 'FAILED')",
            name="verification_status",
        ),
        # A text simulation can never hold an operational evidence status (R4-5).
        CheckConstraint(
            "evidence_status IN ('NOT_REQUIRED', 'NOT_AVAILABLE_IN_SIMULATION')",
            name="evidence_status",
        ),
        CheckConstraint(
            "(status IN ('NOT_STARTED', 'IN_PROGRESS')) = (ended_at IS NULL) "
            "AND (ended_at IS NULL) = (end_reason IS NULL)",
            name="ended",
        ),
        Index("ix_survey_runs_organisation_id_created_at", "organisation_id", "created_at", "id"),
        Index("ix_survey_runs_created_by_created_at", "created_by", "created_at"),
        Index("ix_survey_runs_survey_version_id", "survey_version_id"),
        Index("ix_survey_runs_case_id", "case_id", postgresql_where=text("case_id IS NOT NULL")),
        Index(
            "uq_survey_runs_attempt_id",
            "attempt_id",
            unique=True,
            postgresql_where=text("attempt_id IS NOT NULL"),
        ),
        Index(
            "uq_survey_runs_client_request",
            "created_by",
            "client_request_id",
            unique=True,
            postgresql_where=text("client_request_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    run_kind: Mapped[str] = mapped_column(String(12))
    case_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("callback_cases.id"))
    assignment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("case_assignments.id"))
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("call_attempts.id"))
    survey_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("survey_versions.id"))
    program_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("program_versions.id"))
    snapshot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversation_workflow_snapshots.id"))
    snapshot_hash: Mapped[str] = mapped_column(String(64))
    configuration_hash: Mapped[str | None] = mapped_column(String(64))
    channel: Mapped[str] = mapped_column(String(20))
    requested_delivery_mode: Mapped[str] = mapped_column(String(16))
    delivery_mode: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    conversation_disposition: Mapped[str] = mapped_column(String(32))
    end_reason: Mapped[str | None] = mapped_column(String(40))
    failure_code: Mapped[str | None] = mapped_column(String(40))
    verification_status: Mapped[str] = mapped_column(String(16))
    evidence_status: Mapped[str] = mapped_column(String(32))
    mandatory_declined_count: Mapped[int] = mapped_column(Integer)
    unresolved_count: Mapped[int] = mapped_column(Integer)
    current_state_id: Mapped[str | None] = mapped_column(String(200))
    state_version: Mapped[int] = mapped_column(Integer)
    event_seq: Mapped[int] = mapped_column(Integer)
    version_unavailable_during_run: Mapped[bool] = mapped_column(Boolean)
    is_synthetic: Mapped[bool] = mapped_column(Boolean)
    test_only: Mapped[bool] = mapped_column(Boolean)
    state_document: Mapped[dict[str, Any]] = mapped_column(JSONB)
    protected_document: Mapped[bytes | None] = mapped_column(LargeBinary)
    kek_id: Mapped[str] = mapped_column(String(32))
    wrapped_dek: Mapped[bytes] = mapped_column(LargeBinary)
    aad_version: Mapped[int] = mapped_column(Integer)
    client_request_id: Mapped[uuid.UUID | None] = mapped_column()
    request_hash: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SurveyRunEvent(Base):
    """Everything that happened in a run, accepted or rejected, in order. Append-only."""

    __tablename__ = "survey_run_events"
    __table_args__ = (
        UniqueConstraint("run_id", "seq"),
        CheckConstraint(
            "actor_kind IN ('SYSTEM', 'AGENT', 'OPERATOR', 'CHANNEL')", name="actor_kind"
        ),
        CheckConstraint("result IS NULL OR result IN ('ACCEPTED', 'REJECTED')", name="result"),
        Index(
            "uq_survey_run_events_idempotency_key",
            "run_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("survey_runs.id"))
    seq: Mapped[int] = mapped_column(Integer)
    event_type: Mapped[str] = mapped_column(String(40))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor_kind: Mapped[str] = mapped_column(String(12))
    state_from: Mapped[str | None] = mapped_column(String(200))
    state_to: Mapped[str | None] = mapped_column(String(200))
    state_version_after: Mapped[int] = mapped_column(Integer)
    tool_name: Mapped[str | None] = mapped_column(String(64))
    call_id: Mapped[str | None] = mapped_column(String(128))
    idempotency_key: Mapped[str | None] = mapped_column(String(64))
    arguments_hash: Mapped[str | None] = mapped_column(String(64))
    result: Mapped[str | None] = mapped_column(String(12))
    result_code: Mapped[str | None] = mapped_column(String(48))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB)
    protected_details: Mapped[bytes | None] = mapped_column(LargeBinary)


class ResponseRevision(Base):
    """Every version of the answer to one question in one run. Append-only: a correction is a
    new row that points at the row it replaces."""

    __tablename__ = "response_revisions"
    __table_args__ = (
        UniqueConstraint("run_id", "question_key", "revision_no"),
        CheckConstraint(
            "answer_status IN ('ANSWERED', 'DECLINED', 'UNCLEAR', 'NOT_APPLICABLE')",
            name="answer_status",
        ),
        CheckConstraint(f"applicability IN ({APPLICABILITY})", name="applicability"),
        CheckConstraint(
            "revision_reason IN ('INITIAL', 'CUSTOMER_CORRECTION', "
            "'CONFIRMED_AFTER_LOW_CONFIDENCE', 'NO_LONGER_APPLICABLE', 'APPLICABILITY_RECORDED')",
            name="revision_reason",
        ),
        CheckConstraint(
            "evidence_status IN ('NOT_REQUIRED', 'NOT_AVAILABLE_IN_SIMULATION')",
            name="evidence_status",
        ),
        Index(
            "uq_response_revisions_supersedes",
            "supersedes_revision_id",
            unique=True,
            postgresql_where=text("supersedes_revision_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("survey_runs.id"))
    question_key: Mapped[str] = mapped_column(String(140))
    state_id: Mapped[str] = mapped_column(String(200))
    revision_no: Mapped[int] = mapped_column(Integer)
    answer_status: Mapped[str] = mapped_column(String(16))
    answer_type: Mapped[str] = mapped_column(String(16))
    applicability: Mapped[str] = mapped_column(String(16))
    applicability_cause: Mapped[str | None] = mapped_column(String(32))
    evidence_status: Mapped[str] = mapped_column(String(32))
    revision_reason: Mapped[str] = mapped_column(String(32))
    supersedes_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("response_revisions.id")
    )
    source_event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("survey_run_events.id"))
    answer_document: Mapped[bytes | None] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

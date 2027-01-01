"""Case persistence (logical-data-model.md, CP-02 physical model; ADR-017/018).

No business-context columns: context lives only in the encrypted snapshot (and its
INTERNAL-only masked projection).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from callbacksurvey.core.db import Base

CASE_STATUSES = (
    "PENDING_ASSIGNMENT",
    "READY",
    "SCHEDULED",
    "IN_PROGRESS",
    "PENDING_EVALUATION",
    "PENDING_REVIEW",
    "IN_REVIEW",
    "CLOSED",
    "CANCELLED",
)
ATTEMPT_STATUSES = (
    "CREATED",
    "DIALING",
    "RINGING",
    "CONNECTED",
    "ENDING",
    "ENDED",
    "FAILED",
    "UNKNOWN",
)
LIVE_ATTEMPT_STATUSES = ("CREATED", "DIALING", "RINGING", "CONNECTED", "ENDING", "UNKNOWN")


def _in(values: tuple[str, ...]) -> str:
    return "('" + "', '".join(values) + "')"


class CallbackCase(Base):
    __tablename__ = "callback_cases"
    __table_args__ = (
        UniqueConstraint("request_id"),
        CheckConstraint(f"status IN {_in(CASE_STATUSES)}", name="status"),
        Index("ix_callback_cases_listing", "organisation_id", "created_at", "id"),
        Index("ix_callback_cases_status", "status"),
        Index("ix_callback_cases_program_market", "program_code", "market_code"),
        Index("ix_callback_cases_source_id", "source_id"),
        Index("ix_callback_cases_external_reference_id", "external_reference_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    request_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("callback_requests.id"))
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source_systems.id"))
    source_code: Mapped[str] = mapped_column(String(64))
    external_reference_id: Mapped[str] = mapped_column(String(128))
    program_code: Mapped[str] = mapped_column(String(64))
    market_code: Mapped[str] = mapped_column(String(2))
    program_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("program_versions.id"))
    status: Mapped[str] = mapped_column(String(24))
    is_synthetic: Mapped[bool] = mapped_column()
    assignment_reason: Mapped[str | None] = mapped_column(String(64))
    attention_reason: Mapped[str | None] = mapped_column(String(64))
    evaluation_error: Mapped[str | None] = mapped_column(String(64))
    sla_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    effective_outcome: Mapped[str | None] = mapped_column(String(16))
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested_by: Mapped[str | None] = mapped_column(String(128))
    cancel_reason_code: Mapped[str | None] = mapped_column(String(64))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[str | None] = mapped_column(String(128))
    row_version: Mapped[int] = mapped_column(Integer)
    last_event_sequence: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CaseContextSnapshot(Base):
    __tablename__ = "case_context_snapshots"
    __table_args__ = (UniqueConstraint("case_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("callback_cases.id"))
    program_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("program_versions.id"))
    input_schema_hash: Mapped[str] = mapped_column(String(64))
    kek_id: Mapped[str] = mapped_column(String(32))
    wrapped_dek: Mapped[bytes] = mapped_column(LargeBinary)
    nonce: Mapped[bytes] = mapped_column(LargeBinary)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    aad_version: Mapped[int] = mapped_column(Integer)
    masked_projection: Mapped[dict[str, Any]] = mapped_column(JSONB)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CaseAssignment(Base):
    __tablename__ = "case_assignments"
    __table_args__ = (
        Index(
            "uq_case_assignments_current",
            "case_id",
            unique=True,
            postgresql_where=text("supersedes_id IS NULL"),
        ),
        # An assignment is replaced at most once (reassignment, CP-03).
        Index(
            "uq_case_assignments_supersedes",
            "supersedes_id",
            unique=True,
            postgresql_where=text("supersedes_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("callback_cases.id"))
    program_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("program_versions.id"))
    survey_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("survey_versions.id"))
    assignment_rule_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assignment_rule_versions.id")
    )
    survey_code: Mapped[str] = mapped_column(String(64))
    configuration_hash: Mapped[str] = mapped_column(String(64))
    basis: Mapped[str] = mapped_column(String(32))
    actor_type: Mapped[str] = mapped_column(String(16))
    actor_ref: Mapped[str] = mapped_column(String(128))
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("case_assignments.id"))
    reason_code: Mapped[str | None] = mapped_column(String(40))


class CaseEvent(Base):
    __tablename__ = "case_events"
    __table_args__ = (UniqueConstraint("case_id", "sequence"),)

    event_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("callback_cases.id"))
    sequence: Mapped[int] = mapped_column(Integer)
    event_type: Mapped[str] = mapped_column(String(64))
    schema_version: Mapped[int] = mapped_column(Integer)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor_type: Mapped[str] = mapped_column(String(16))
    actor_ref: Mapped[str] = mapped_column(String(128))
    correlation_id: Mapped[str] = mapped_column(String(128))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)


class CallAttempt(Base):
    """CP-02: schema only. Written exclusively by the test factory under tests/ (D-05)."""

    __tablename__ = "call_attempts"
    __table_args__ = (
        UniqueConstraint("case_id", "attempt_no"),
        CheckConstraint(f"status IN {_in(ATTEMPT_STATUSES)}", name="status"),
        Index(
            "uq_call_attempts_one_live",
            "case_id",
            unique=True,
            postgresql_where=text(f"status IN {_in(LIVE_ATTEMPT_STATUSES)}"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("callback_cases.id"))
    attempt_no: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    channel: Mapped[str] = mapped_column(String(16))
    technical_disposition: Mapped[str | None] = mapped_column(String(32))
    conversation_disposition: Mapped[str] = mapped_column(String(32))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

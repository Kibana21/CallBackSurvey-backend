"""Assignment decisions (cp03-data-model.md §3): one append-only row per evaluation.

`summary` is INTERNAL; `detail` is protected (returned only with `case.read_context`). Neither
holds a customer value: only codes, field names and configured comparison values.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from callbacksurvey.core.db import Base

TRIGGERS = ("INTAKE", "REEVALUATION", "MANUAL_SELECTION")


class AssignmentDecision(Base):
    __tablename__ = "assignment_decisions"
    __table_args__ = (
        UniqueConstraint("case_id", "sequence"),
        CheckConstraint(
            "trigger IN ('INTAKE', 'REEVALUATION', 'MANUAL_SELECTION')", name="trigger"
        ),
        CheckConstraint("outcome IN ('ASSIGNED', 'PENDING')", name="outcome"),
        CheckConstraint(
            "(outcome = 'ASSIGNED') = (survey_version_id IS NOT NULL "
            "AND case_assignment_id IS NOT NULL)",
            name="assigned",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("callback_cases.id"))
    sequence: Mapped[int] = mapped_column(Integer)
    trigger: Mapped[str] = mapped_column(String(20))
    program_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("program_versions.id"))
    assignment_rule_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("assignment_rule_versions.id")
    )
    outcome: Mapped[str] = mapped_column(String(12))
    basis: Mapped[str | None] = mapped_column(String(32))
    pending_reason: Mapped[str | None] = mapped_column(String(64))
    reason_code: Mapped[str | None] = mapped_column(String(40))
    survey_version_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("survey_versions.id"))
    case_assignment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("case_assignments.id"))
    actor_type: Mapped[str] = mapped_column(String(16))
    actor_ref: Mapped[str] = mapped_column(String(128))
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    correlation_id: Mapped[str] = mapped_column(String(128))
    summary: Mapped[dict[str, Any]] = mapped_column(JSONB)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB)

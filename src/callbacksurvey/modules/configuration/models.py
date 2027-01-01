"""Configuration persistence: relational version metadata + JSONB documents (ADR-017)."""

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
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from callbacksurvey.core.db import Base

VERSION_STATES = (
    "DRAFT",
    "STAGING",
    "PENDING_APPROVAL",
    "APPROVED",
    "ACTIVE",
    "SUPERSEDED",
    "ARCHIVED",
)
_STATE_CHECK = "state IN ('" + "', '".join(VERSION_STATES) + "')"


class Program(Base):
    __tablename__ = "programs"
    __table_args__ = (UniqueConstraint("organisation_id", "program_code", "market_code"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    program_code: Mapped[str] = mapped_column(String(64))
    market_code: Mapped[str] = mapped_column(String(2))
    title: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProgramVersion(Base):
    __tablename__ = "program_versions"
    __table_args__ = (
        UniqueConstraint("program_id", "version_no"),
        CheckConstraint(_STATE_CHECK, name="state"),
        Index(
            "uq_program_versions_one_active",
            "program_id",
            unique=True,
            postgresql_where=text("state = 'ACTIVE'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    program_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("programs.id"))
    version_no: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(20))
    test_only: Mapped[bool] = mapped_column(Boolean)
    manual_intake_allowed: Mapped[bool] = mapped_column(Boolean)
    input_schema: Mapped[dict[str, Any]] = mapped_column(JSONB)
    classification_map: Mapped[dict[str, Any]] = mapped_column(JSONB)
    input_schema_hash: Mapped[str] = mapped_column(String(64))
    content_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Survey(Base):
    __tablename__ = "surveys"
    __table_args__ = (UniqueConstraint("organisation_id", "survey_code", "market_code"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    survey_code: Mapped[str] = mapped_column(String(64))
    market_code: Mapped[str] = mapped_column(String(2))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SurveyVersion(Base):
    __tablename__ = "survey_versions"
    __table_args__ = (
        UniqueConstraint("survey_id", "version_no"),
        CheckConstraint(_STATE_CHECK, name="state"),
        CheckConstraint(
            "(definition_document IS NULL) = (definition_hash IS NULL)", name="definition_pair"
        ),
        Index(
            "uq_survey_versions_one_active",
            "survey_id",
            unique=True,
            postgresql_where=text("state = 'ACTIVE'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    survey_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("surveys.id"))
    version_no: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(120))
    content_hash: Mapped[str] = mapped_column(String(64))
    definition_document: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    definition_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AssignmentRuleVersion(Base):
    __tablename__ = "assignment_rule_versions"
    __table_args__ = (
        UniqueConstraint("program_version_id", "version_no"),
        CheckConstraint(_STATE_CHECK, name="state"),
        Index(
            "uq_assignment_rule_versions_one_active",
            "program_version_id",
            unique=True,
            postgresql_where=text("state = 'ACTIVE'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    program_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("program_versions.id"))
    version_no: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(20))
    rule_schema_version: Mapped[int] = mapped_column(Integer)
    rule_document: Mapped[dict[str, Any]] = mapped_column(JSONB)
    content_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

"""Configuration persistence: relational version metadata + JSONB documents (ADR-017)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    SmallInteger,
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
    "REJECTED",
    "WITHDRAWN",
    "ARCHIVED",
)
CANDIDATE_STATES = ("STAGING", "PENDING_APPROVAL", "APPROVED")
ARTEFACT_TYPES = (
    "PROGRAM",
    "QUESTION_MODULE",
    "CONVERSATION_PROFILE",
    "SURVEY",
    "ASSIGNMENT_RULE_SET",
)
_ARTEFACT_CHECK = "artefact_type IN ('" + "', '".join(ARTEFACT_TYPES) + "')"
_CANDIDATE_WHERE = "state IN ('STAGING', 'PENDING_APPROVAL', 'APPROVED')"


class AuthoringColumns:
    """Columns shared by every versioned artefact (cp03-data-model.md §2; migration 0010)."""

    row_version: Mapped[int] = mapped_column(Integer, server_default="0")
    created_by: Mapped[str] = mapped_column(String(128), server_default="system:seed")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_by: Mapped[str] = mapped_column(String(128), server_default="system:seed")
    change_note: Mapped[str | None] = mapped_column(String(1000))
    hash_version: Mapped[int] = mapped_column(SmallInteger, server_default="1")
    frozen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def _lifecycle_indexes(table: str, parent: str) -> tuple[Index, Index]:
    return (
        Index(
            f"uq_{table}_one_draft", parent, unique=True, postgresql_where=text("state = 'DRAFT'")
        ),
        Index(
            f"uq_{table}_one_candidate",
            parent,
            unique=True,
            postgresql_where=text(_CANDIDATE_WHERE),
        ),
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


class ProgramVersion(AuthoringColumns, Base):
    __tablename__ = "program_versions"
    __table_args__ = (
        UniqueConstraint("program_id", "version_no"),
        CheckConstraint(_STATE_CHECK, name="state"),
        CheckConstraint("test_only", name="test_only"),
        *_lifecycle_indexes("program_versions", "program_id"),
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
    program_document: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("""'{"derived_facts": []}'::jsonb""")
    )
    based_on_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("program_versions.id", name="fk_program_versions_based_on")
    )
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
    title: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SurveyVersion(AuthoringColumns, Base):
    __tablename__ = "survey_versions"
    __table_args__ = (
        UniqueConstraint("survey_id", "version_no"),
        CheckConstraint(_STATE_CHECK, name="state"),
        *_lifecycle_indexes("survey_versions", "survey_id"),
        CheckConstraint("test_only", name="test_only"),
        CheckConstraint(
            "state IN ('DRAFT', 'ARCHIVED') "
            "OR (definition_document IS NULL) = (definition_hash IS NULL)",
            name="definition_pair",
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
    definition_schema_version: Mapped[int | None] = mapped_column(SmallInteger)
    conversation_profile_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversation_profile_versions.id", name="fk_survey_versions_profile_version")
    )
    input_contract: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True))
    test_only: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    reference_program_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("program_versions.id", name="fk_survey_versions_reference_program")
    )
    based_on_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("survey_versions.id", name="fk_survey_versions_based_on")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AssignmentRuleVersion(AuthoringColumns, Base):
    __tablename__ = "assignment_rule_versions"
    __table_args__ = (
        UniqueConstraint("program_version_id", "version_no"),
        CheckConstraint(_STATE_CHECK, name="state"),
        *_lifecycle_indexes("assignment_rule_versions", "program_version_id"),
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
    test_scenarios: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    based_on_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("assignment_rule_versions.id", name="fk_assignment_rule_versions_based_on")
    )
    content_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class QuestionModule(Base):
    __tablename__ = "question_modules"
    __table_args__ = (
        UniqueConstraint(
            "organisation_id", "module_code", "market_code", name="uq_question_modules_code"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    module_code: Mapped[str] = mapped_column(String(64))
    market_code: Mapped[str] = mapped_column(String(2))
    title: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_by: Mapped[str] = mapped_column(String(128))


class QuestionModuleVersion(AuthoringColumns, Base):
    __tablename__ = "question_module_versions"
    __table_args__ = (
        UniqueConstraint("module_id", "version_no"),
        CheckConstraint(_STATE_CHECK, name="state"),
        CheckConstraint("test_only", name="test_only"),
        CheckConstraint("kind IN ('OPENING', 'IDENTITY', 'STANDARD', 'CONCLUSION')", name="kind"),
        *_lifecycle_indexes("question_module_versions", "module_id"),
        Index(
            "uq_question_module_versions_one_active",
            "module_id",
            unique=True,
            postgresql_where=text("state = 'ACTIVE'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    module_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("question_modules.id", name="fk_question_module_versions_module_id")
    )
    version_no: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(20))
    kind: Mapped[str] = mapped_column(String(12))
    title: Mapped[str] = mapped_column(String(120))
    test_only: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    content_hash: Mapped[str] = mapped_column(String(64))
    definition_document: Mapped[dict[str, Any]] = mapped_column(JSONB)
    input_contract: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True))
    reference_program_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("program_versions.id", name="fk_question_module_versions_reference_program")
    )
    based_on_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("question_module_versions.id", name="fk_question_module_versions_based_on")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ConversationProfile(Base):
    __tablename__ = "conversation_profiles"
    __table_args__ = (
        UniqueConstraint(
            "organisation_id", "profile_code", "market_code", name="uq_conversation_profiles_code"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    profile_code: Mapped[str] = mapped_column(String(64))
    market_code: Mapped[str] = mapped_column(String(2))
    title: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_by: Mapped[str] = mapped_column(String(128))


class ConversationProfileVersion(AuthoringColumns, Base):
    __tablename__ = "conversation_profile_versions"
    __table_args__ = (
        UniqueConstraint("profile_id", "version_no"),
        CheckConstraint(_STATE_CHECK, name="state"),
        CheckConstraint("test_only", name="test_only"),
        *_lifecycle_indexes("conversation_profile_versions", "profile_id"),
        Index(
            "uq_conversation_profile_versions_one_active",
            "profile_id",
            unique=True,
            postgresql_where=text("state = 'ACTIVE'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    profile_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversation_profiles.id", name="fk_conversation_profile_versions_profile_id")
    )
    version_no: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(120))
    test_only: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    content_hash: Mapped[str] = mapped_column(String(64))
    definition_document: Mapped[dict[str, Any]] = mapped_column(JSONB)
    based_on_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "conversation_profile_versions.id", name="fk_conversation_profile_versions_based_on"
        )
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SurveyModuleRef(Base):
    """The sections of a survey version and the module version each one pins ("where used").
    Inline sections, and references that do not resolve yet, have no module version."""

    __tablename__ = "survey_module_refs"
    __table_args__ = (
        UniqueConstraint("survey_version_id", "alias"),
        Index("ix_survey_module_refs_module_version_id", "module_version_id"),
    )

    survey_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("survey_versions.id", name="fk_survey_module_refs_survey_version"),
        primary_key=True,
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    alias: Mapped[str] = mapped_column(String(64))
    module_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "question_module_versions.id",
            name="fk_survey_module_refs_module_version",
            ondelete="RESTRICT",
        )
    )


class ConfigurationVersionAuthor(Base):
    """Everyone who created or saved a version while it was a draft (SOD-001 at decision time)."""

    __tablename__ = "configuration_version_authors"
    __table_args__ = (CheckConstraint(_ARTEFACT_CHECK, name="artefact_type"),)

    artefact_type: Mapped[str] = mapped_column(String(24), primary_key=True)
    version_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    actor_ref: Mapped[str] = mapped_column(String(128), primary_key=True)
    first_saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ConfigurationReview(Base):
    """One submission for approval with its immutable release evidence."""

    __tablename__ = "configuration_reviews"
    __table_args__ = (
        CheckConstraint(_ARTEFACT_CHECK, name="artefact_type"),
        CheckConstraint(
            "decision IS NULL OR decision IN ('APPROVED', 'REJECTED', 'CANCELLED')", name="decision"
        ),
        Index(
            "uq_configuration_reviews_one_open",
            "artefact_type",
            "version_id",
            unique=True,
            postgresql_where=text("decision IS NULL"),
        ),
        Index("ix_configuration_reviews_submitted_at", "organisation_id", "submitted_at", "id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    artefact_type: Mapped[str] = mapped_column(String(24))
    version_id: Mapped[uuid.UUID] = mapped_column()
    bundle_id: Mapped[uuid.UUID | None] = mapped_column()
    market_code: Mapped[str] = mapped_column(String(2))
    content_hash: Mapped[str] = mapped_column(String(64))
    submitted_by: Mapped[str] = mapped_column(String(128))
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    change_note: Mapped[str] = mapped_column(String(1000))
    decision: Mapped[str | None] = mapped_column(String(12))
    decided_by: Mapped[str | None] = mapped_column(String(128))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_comment: Mapped[str | None] = mapped_column(String(1000))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB)


class ConfigurationLifecycleEvent(Base):
    """Append-only history of every state transition of every configuration version."""

    __tablename__ = "configuration_lifecycle_events"
    __table_args__ = (
        CheckConstraint(_ARTEFACT_CHECK, name="artefact_type"),
        UniqueConstraint("seq"),
        Index("ix_configuration_lifecycle_events_version_id_seq", "version_id", "seq"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True))
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    artefact_type: Mapped[str] = mapped_column(String(24))
    artefact_id: Mapped[uuid.UUID] = mapped_column()
    version_id: Mapped[uuid.UUID] = mapped_column()
    version_no: Mapped[int] = mapped_column(Integer)
    from_state: Mapped[str | None] = mapped_column(String(20))
    to_state: Mapped[str] = mapped_column(String(20))
    command: Mapped[str] = mapped_column(String(24))
    actor_type: Mapped[str] = mapped_column(String(12))
    actor_ref: Mapped[str] = mapped_column(String(128))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    correlation_id: Mapped[str] = mapped_column(String(128))
    content_hash: Mapped[str | None] = mapped_column(String(64))
    comment: Mapped[str | None] = mapped_column(String(1000))
    reason_code: Mapped[str | None] = mapped_column(String(40))


class ConfigurationVersionHold(Base):
    """A hold on a published survey version (configuration-authoring.md §12). The version's
    state and content are untouched; placement is immutable and the release is written once."""

    __tablename__ = "configuration_version_holds"
    __table_args__ = (
        Index(
            "uq_configuration_version_holds_open",
            "survey_version_id",
            unique=True,
            postgresql_where=text("released_at IS NULL"),
        ),
        Index("ix_configuration_version_holds_survey_version_id", "survey_version_id", "placed_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    survey_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("survey_versions.id"))
    reason_code: Mapped[str] = mapped_column(String(40))
    comment: Mapped[str] = mapped_column(String(1000))
    placed_by: Mapped[str] = mapped_column(String(128))
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    released_by: Mapped[str | None] = mapped_column(String(128))
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    release_comment: Mapped[str | None] = mapped_column(String(1000))
    correlation_id: Mapped[str] = mapped_column(String(128))

"""Source registry persistence (logical-data-model.md, CP-02 physical model)."""

from __future__ import annotations

import uuid
from datetime import datetime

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
from sqlalchemy.orm import Mapped, mapped_column

from callbacksurvey.core.db import Base


class SourceSystem(Base):
    __tablename__ = "source_systems"
    __table_args__ = (
        UniqueConstraint("organisation_id", "source_code"),
        CheckConstraint("source_type IN ('API', 'MANUAL')", name="source_type"),
        CheckConstraint(
            "(source_type = 'API') = "
            "(identity_client_id IS NOT NULL AND identity_issuer IS NOT NULL)",
            name="binding_matches_type",
        ),
        Index(
            "uq_source_systems_identity_binding",
            "identity_issuer",
            "identity_client_id",
            unique=True,
            postgresql_where=text("identity_client_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    source_code: Mapped[str] = mapped_column(String(64))
    source_type: Mapped[str] = mapped_column(String(8))
    is_synthetic: Mapped[bool] = mapped_column(Boolean)
    active: Mapped[bool] = mapped_column(Boolean)
    identity_issuer: Mapped[str | None] = mapped_column(String(512))
    identity_client_id: Mapped[str | None] = mapped_column(String(256))
    row_version: Mapped[int] = mapped_column(Integer, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(String(128))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_by: Mapped[str] = mapped_column(String(128))


class SourceProgramGrant(Base):
    __tablename__ = "source_program_grants"

    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source_systems.id"), primary_key=True)
    program_code: Mapped[str] = mapped_column(String(64), primary_key=True)
    market_code: Mapped[str] = mapped_column(String(2), primary_key=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    granted_by: Mapped[str] = mapped_column(String(128))

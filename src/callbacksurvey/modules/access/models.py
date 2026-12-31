"""Access-control persistence (access-control-model.md; logical-data-model.md)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    ARRAY,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from callbacksurvey.core.db import Base


class Principal(Base):
    __tablename__ = "principals"
    __table_args__ = (
        UniqueConstraint("organisation_id", "principal_type", "external_ref"),
        CheckConstraint("principal_type IN ('USER', 'GROUP')", name="principal_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    principal_type: Mapped[str] = mapped_column(String(8))
    external_ref: Mapped[str] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Permission(Base):
    __tablename__ = "permissions"

    code: Mapped[str] = mapped_column(String(64), primary_key=True)
    description: Mapped[str] = mapped_column(Text)
    enforced_from_checkpoint: Mapped[str] = mapped_column(String(8))


class Role(Base):
    __tablename__ = "roles"

    code: Mapped[str] = mapped_column(String(64), primary_key=True)
    description: Mapped[str] = mapped_column(Text)


class RolePermission(Base):
    __tablename__ = "role_permissions"
    __table_args__ = (CheckConstraint("scope_level IN ('O', 'S', 'T')", name="scope_level"),)

    role_code: Mapped[str] = mapped_column(ForeignKey("roles.code"), primary_key=True)
    permission_code: Mapped[str] = mapped_column(ForeignKey("permissions.code"), primary_key=True)
    scope_level: Mapped[str] = mapped_column(String(1))
    staging_only: Mapped[bool] = mapped_column(Boolean, server_default="false")


class SodRule(Base):
    __tablename__ = "sod_rules"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    description: Mapped[str] = mapped_column(Text)


class RoleAssignment(Base):
    __tablename__ = "role_assignments"
    __table_args__ = (
        CheckConstraint("char_length(reason) BETWEEN 1 AND 500", name="reason_length"),
        CheckConstraint(
            "(revoked_at IS NULL AND revoked_by IS NULL AND revoke_reason IS NULL) OR "
            "(revoked_at IS NOT NULL AND revoked_by IS NOT NULL AND revoke_reason IS NOT NULL)",
            name="revocation_consistent",
        ),
        Index(
            "uq_role_assignments_active_scope",
            "principal_id",
            "role_code",
            "scope_digest",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index("ix_role_assignments_granted", "granted_at", "id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    principal_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("principals.id"), index=True)
    role_code: Mapped[str] = mapped_column(ForeignKey("roles.code"))
    market_codes: Mapped[list[str] | None] = mapped_column(ARRAY(String(2)))
    program_codes: Mapped[list[str] | None] = mapped_column(ARRAY(String(64)))
    source_codes: Mapped[list[str] | None] = mapped_column(ARRAY(String(64)))
    scope_digest: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(Text)
    granted_by: Mapped[str] = mapped_column(String(128))
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[str | None] = mapped_column(String(128))
    revoke_reason: Mapped[str | None] = mapped_column(Text)
    row_version: Mapped[int] = mapped_column(Integer, server_default="0")

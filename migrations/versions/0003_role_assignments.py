"""Role assignments (append-style; revocation retains the row).

Revision ID: 0003
Revises: 0002
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "role_assignments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column("role_code", sa.String(64), nullable=False),
        sa.Column("market_codes", postgresql.ARRAY(sa.String(2)), nullable=True),
        sa.Column("program_codes", postgresql.ARRAY(sa.String(64)), nullable=True),
        sa.Column("source_codes", postgresql.ARRAY(sa.String(64)), nullable=True),
        sa.Column("scope_digest", sa.String(64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("granted_by", sa.String(128), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.String(128), nullable=True),
        sa.Column("revoke_reason", sa.Text(), nullable=True),
        sa.Column("row_version", sa.Integer(), server_default="0", nullable=False),
        sa.CheckConstraint(
            "char_length(reason) BETWEEN 1 AND 500", name="ck_role_assignments_reason_length"
        ),
        sa.CheckConstraint(
            "(revoked_at IS NULL AND revoked_by IS NULL AND revoke_reason IS NULL) OR "
            "(revoked_at IS NOT NULL AND revoked_by IS NOT NULL AND revoke_reason IS NOT NULL)",
            name="ck_role_assignments_revocation_consistent",
        ),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name="fk_role_assignments_organisation_id_organisations",
        ),
        sa.ForeignKeyConstraint(
            ["principal_id"], ["principals.id"], name="fk_role_assignments_principal_id_principals"
        ),
        sa.ForeignKeyConstraint(
            ["role_code"], ["roles.code"], name="fk_role_assignments_role_code_roles"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_role_assignments"),
    )
    op.create_index("ix_role_assignments_principal_id", "role_assignments", ["principal_id"])
    op.create_index("ix_role_assignments_granted", "role_assignments", ["granted_at", "id"])
    op.create_index(
        "uq_role_assignments_active_scope",
        "role_assignments",
        ["principal_id", "role_code", "scope_digest"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("role_assignments")

"""Source registry and machine identity binding (CP-02B; access-control-model.md §8).

Revision ID: 0006
Revises: 0005
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "source_systems",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("source_code", sa.String(64), nullable=False),
        sa.Column("source_type", sa.String(8), nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("identity_issuer", sa.String(512), nullable=True),
        sa.Column("identity_client_id", sa.String(256), nullable=True),
        sa.Column("row_version", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(128), nullable=False),
        sa.CheckConstraint(
            "source_type IN ('API', 'MANUAL')", name="ck_source_systems_source_type"
        ),
        sa.CheckConstraint(
            "(source_type = 'API') = (identity_client_id IS NOT NULL AND identity_issuer IS NOT NULL)",
            name="ck_source_systems_binding_matches_type",
        ),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name="fk_source_systems_organisation_id_organisations",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_source_systems"),
        sa.UniqueConstraint(
            "organisation_id", "source_code", name="uq_source_systems_organisation_id_source_code"
        ),
    )
    op.create_index(
        "uq_source_systems_identity_binding",
        "source_systems",
        ["identity_issuer", "identity_client_id"],
        unique=True,
        postgresql_where=sa.text("identity_client_id IS NOT NULL"),
    )
    op.create_table(
        "source_program_grants",
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("program_code", sa.String(64), nullable=False),
        sa.Column("market_code", sa.String(2), nullable=False),
        sa.Column(
            "granted_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("granted_by", sa.String(128), nullable=False),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["source_systems.id"],
            name="fk_source_program_grants_source_id_source_systems",
        ),
        sa.PrimaryKeyConstraint(
            "source_id", "program_code", "market_code", name="pk_source_program_grants"
        ),
    )


def downgrade() -> None:
    # Downgrade is only permitted on the validated test database (env.py guard).
    op.drop_table("source_program_grants")
    op.drop_index("uq_source_systems_identity_binding", table_name="source_systems")
    op.drop_table("source_systems")

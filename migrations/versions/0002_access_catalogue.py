"""Access catalogue tables and frozen seed v1 (access-control-model.md).

Revision ID: 0002
Revises: 0001
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from callbacksurvey.modules.access import seed_v1

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    permissions = op.create_table(
        "permissions",
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("enforced_from_checkpoint", sa.String(8), nullable=False),
        sa.PrimaryKeyConstraint("code", name="pk_permissions"),
    )
    roles = op.create_table(
        "roles",
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("code", name="pk_roles"),
    )
    role_permissions = op.create_table(
        "role_permissions",
        sa.Column("role_code", sa.String(64), nullable=False),
        sa.Column("permission_code", sa.String(64), nullable=False),
        sa.Column("scope_level", sa.String(1), nullable=False),
        sa.Column("staging_only", sa.Boolean(), server_default="false", nullable=False),
        sa.CheckConstraint(
            "scope_level IN ('O', 'S', 'T')", name="ck_role_permissions_scope_level"
        ),
        sa.ForeignKeyConstraint(
            ["permission_code"],
            ["permissions.code"],
            name="fk_role_permissions_permission_code_permissions",
        ),
        sa.ForeignKeyConstraint(
            ["role_code"], ["roles.code"], name="fk_role_permissions_role_code_roles"
        ),
        sa.PrimaryKeyConstraint("role_code", "permission_code", name="pk_role_permissions"),
    )
    sod_rules = op.create_table(
        "sod_rules",
        sa.Column("id", sa.String(16), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_sod_rules"),
    )
    op.bulk_insert(
        permissions,
        [
            {"code": c, "description": d, "enforced_from_checkpoint": cp}
            for c, d, cp in seed_v1.PERMISSIONS
        ],
    )
    op.bulk_insert(roles, [{"code": c, "description": d} for c, d in seed_v1.ROLES])
    op.bulk_insert(
        role_permissions,
        [
            {"role_code": r, "permission_code": p, "scope_level": lvl, "staging_only": st}
            for r, p, lvl, st in seed_v1.ROLE_PERMISSIONS
        ],
    )
    op.bulk_insert(sod_rules, [{"id": i, "description": d} for i, d in seed_v1.SOD_RULES])


def downgrade() -> None:
    op.drop_table("sod_rules")
    op.drop_table("role_permissions")
    op.drop_table("roles")
    op.drop_table("permissions")

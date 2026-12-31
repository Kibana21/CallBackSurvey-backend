"""Audit events, chain heads, checkpoints and immutability triggers (ADR-014/016).

Revision ID: 0004
Revises: 0003

Development limitation (ADR-016): the shared database credential owns these objects and can
disable the triggers. Production adds role-based append-only grants (CP-09).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "audit_events",
        sa.Column("audit_event_id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("chain_id", sa.String(128), nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "recorded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("actor_type", sa.String(16), nullable=False),
        sa.Column("actor_ref", sa.String(128), nullable=True),
        sa.Column("action", sa.String(128), nullable=False),
        sa.Column("entity_type", sa.String(64), nullable=True),
        sa.Column("entity_ref", sa.String(128), nullable=True),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("correlation_id", sa.String(128), nullable=False),
        sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("hash_version", sa.Integer(), nullable=False),
        sa.Column("prev_hash", sa.String(64), nullable=False),
        sa.Column("hash", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name="fk_audit_events_organisation_id_organisations",
        ),
        sa.PrimaryKeyConstraint("audit_event_id", name="pk_audit_events"),
        sa.UniqueConstraint("chain_id", "sequence", name="uq_audit_events_chain_id_sequence"),
    )
    for name, cols in {
        "ix_audit_events_occurred_at": ["occurred_at"],
        "ix_audit_events_action": ["action"],
        "ix_audit_events_entity": ["entity_type", "entity_ref"],
        "ix_audit_events_actor_ref": ["actor_ref"],
        "ix_audit_events_correlation_id": ["correlation_id"],
    }.items():
        op.create_index(name, "audit_events", cols)
    op.create_table(
        "audit_chain_heads",
        sa.Column("chain_id", sa.String(128), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("last_sequence", sa.BigInteger(), nullable=False),
        sa.Column("last_hash", sa.String(64), nullable=False),
        sa.Column("row_version", sa.Integer(), server_default="0", nullable=False),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name="fk_audit_chain_heads_organisation_id_organisations",
        ),
        sa.PrimaryKeyConstraint("chain_id", name="pk_audit_chain_heads"),
    )
    op.create_table(
        "audit_checkpoints",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("chain_id", sa.String(128), nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("hash", sa.String(64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("anchor_state", sa.String(16), server_default="NOT_ANCHORED", nullable=False),
        sa.Column("anchor_ref", sa.String(256), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_audit_checkpoints"),
        sa.UniqueConstraint("chain_id", "sequence", name="uq_audit_checkpoints_chain_id_sequence"),
    )
    op.execute("""
        CREATE FUNCTION audit_events_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'AUDIT_IMMUTABLE: audit events are append-only'
                USING ERRCODE = 'P0001';
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER audit_events_no_update_delete BEFORE UPDATE OR DELETE ON audit_events
        FOR EACH ROW EXECUTE FUNCTION audit_events_immutable();
    """)
    op.execute("""
        CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events
        FOR EACH STATEMENT EXECUTE FUNCTION audit_events_immutable();
    """)


def downgrade() -> None:
    # Downgrade is only permitted on the validated test database (env.py guard).
    op.execute("DROP TRIGGER IF EXISTS audit_events_no_truncate ON audit_events")
    op.execute("DROP TRIGGER IF EXISTS audit_events_no_update_delete ON audit_events")
    op.execute("DROP FUNCTION IF EXISTS audit_events_immutable()")
    op.drop_table("audit_checkpoints")
    op.drop_table("audit_chain_heads")
    op.drop_table("audit_events")

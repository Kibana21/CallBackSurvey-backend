"""Intake and case tables: requests, cases, encrypted snapshots, assignments, case events, outbox.

CP-02D; ADR-011/017/018. Snapshots, assignments and case events are append-only (triggers).
No business-context column exists in any of these tables (ADR-017).
Development limitation (ADR-016): the shared credential can disable these triggers.

Revision ID: 0008
Revises: 0007
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APPEND_ONLY = ("case_context_snapshots", "case_assignments", "case_events")


def upgrade() -> None:
    op.create_table(
        "outbox_events",
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("aggregate_type", sa.String(length=64), nullable=False),
        sa.Column("aggregate_id", sa.Uuid(), nullable=False),
        sa.Column("aggregate_version", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=128), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("envelope", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("publish_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("event_id", name=op.f("pk_outbox_events")),
    )
    op.create_index(
        "ix_outbox_events_unpublished",
        "outbox_events",
        ["available_at"],
        unique=False,
        postgresql_where=sa.text("published_at IS NULL"),
    )
    op.create_table(
        "callback_requests",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("external_reference_id", sa.String(length=128), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("hash_key_id", sa.String(length=32), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("correlation_id", sa.String(length=128), nullable=False),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name=op.f("fk_callback_requests_organisation_id_organisations"),
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["source_systems.id"],
            name=op.f("fk_callback_requests_source_id_source_systems"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_callback_requests")),
        sa.UniqueConstraint(
            "source_id",
            "external_reference_id",
            name=op.f("uq_callback_requests_source_id_external_reference_id"),
        ),
    )
    op.create_table(
        "callback_cases",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("source_code", sa.String(length=64), nullable=False),
        sa.Column("external_reference_id", sa.String(length=128), nullable=False),
        sa.Column("program_code", sa.String(length=64), nullable=False),
        sa.Column("market_code", sa.String(length=2), nullable=False),
        sa.Column("program_version_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.Column("assignment_reason", sa.String(length=64), nullable=True),
        sa.Column("attention_reason", sa.String(length=64), nullable=True),
        sa.Column("evaluation_error", sa.String(length=64), nullable=True),
        sa.Column("sla_due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("effective_outcome", sa.String(length=16), nullable=True),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_requested_by", sa.String(length=128), nullable=True),
        sa.Column("cancel_reason_code", sa.String(length=64), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_by", sa.String(length=128), nullable=True),
        sa.Column("row_version", sa.Integer(), nullable=False),
        sa.Column("last_event_sequence", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('PENDING_ASSIGNMENT', 'READY', 'SCHEDULED', 'IN_PROGRESS', 'PENDING_EVALUATION', 'PENDING_REVIEW', 'IN_REVIEW', 'CLOSED', 'CANCELLED')",
            name=op.f("ck_callback_cases_status"),
        ),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name=op.f("fk_callback_cases_organisation_id_organisations"),
        ),
        sa.ForeignKeyConstraint(
            ["program_version_id"],
            ["program_versions.id"],
            name=op.f("fk_callback_cases_program_version_id_program_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["callback_requests.id"],
            name=op.f("fk_callback_cases_request_id_callback_requests"),
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["source_systems.id"],
            name=op.f("fk_callback_cases_source_id_source_systems"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_callback_cases")),
        sa.UniqueConstraint("request_id", name=op.f("uq_callback_cases_request_id")),
    )
    op.create_index(
        "ix_callback_cases_external_reference_id",
        "callback_cases",
        ["external_reference_id"],
        unique=False,
    )
    op.create_index(
        "ix_callback_cases_listing",
        "callback_cases",
        ["organisation_id", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_callback_cases_program_market",
        "callback_cases",
        ["program_code", "market_code"],
        unique=False,
    )
    op.create_index("ix_callback_cases_source_id", "callback_cases", ["source_id"], unique=False)
    op.create_index("ix_callback_cases_status", "callback_cases", ["status"], unique=False)
    op.create_table(
        "case_assignments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("program_version_id", sa.Uuid(), nullable=False),
        sa.Column("survey_version_id", sa.Uuid(), nullable=False),
        sa.Column("assignment_rule_version_id", sa.Uuid(), nullable=False),
        sa.Column("survey_code", sa.String(length=64), nullable=False),
        sa.Column("configuration_hash", sa.String(length=64), nullable=False),
        sa.Column("basis", sa.String(length=32), nullable=False),
        sa.Column("actor_type", sa.String(length=16), nullable=False),
        sa.Column("actor_ref", sa.String(length=128), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("supersedes_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(
            ["assignment_rule_version_id"],
            ["assignment_rule_versions.id"],
            name=op.f("fk_case_assignments_assignment_rule_version_id_assignment_rule_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["callback_cases.id"],
            name=op.f("fk_case_assignments_case_id_callback_cases"),
        ),
        sa.ForeignKeyConstraint(
            ["program_version_id"],
            ["program_versions.id"],
            name=op.f("fk_case_assignments_program_version_id_program_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["supersedes_id"],
            ["case_assignments.id"],
            name=op.f("fk_case_assignments_supersedes_id_case_assignments"),
        ),
        sa.ForeignKeyConstraint(
            ["survey_version_id"],
            ["survey_versions.id"],
            name=op.f("fk_case_assignments_survey_version_id_survey_versions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_case_assignments")),
    )
    op.create_index(
        "uq_case_assignments_current",
        "case_assignments",
        ["case_id"],
        unique=True,
        postgresql_where=sa.text("supersedes_id IS NULL"),
    )
    op.create_table(
        "case_context_snapshots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("program_version_id", sa.Uuid(), nullable=False),
        sa.Column("input_schema_hash", sa.String(length=64), nullable=False),
        sa.Column("kek_id", sa.String(length=32), nullable=False),
        sa.Column("wrapped_dek", sa.LargeBinary(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("aad_version", sa.Integer(), nullable=False),
        sa.Column("masked_projection", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["callback_cases.id"],
            name=op.f("fk_case_context_snapshots_case_id_callback_cases"),
        ),
        sa.ForeignKeyConstraint(
            ["program_version_id"],
            ["program_versions.id"],
            name=op.f("fk_case_context_snapshots_program_version_id_program_versions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_case_context_snapshots")),
        sa.UniqueConstraint("case_id", name=op.f("uq_case_context_snapshots_case_id")),
    )
    op.create_table(
        "case_events",
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_type", sa.String(length=16), nullable=False),
        sa.Column("actor_ref", sa.String(length=128), nullable=False),
        sa.Column("correlation_id", sa.String(length=128), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.ForeignKeyConstraint(
            ["case_id"], ["callback_cases.id"], name=op.f("fk_case_events_case_id_callback_cases")
        ),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name=op.f("fk_case_events_organisation_id_organisations"),
        ),
        sa.PrimaryKeyConstraint("event_id", name=op.f("pk_case_events")),
        sa.UniqueConstraint("case_id", "sequence", name=op.f("uq_case_events_case_id_sequence")),
    )

    for table in APPEND_ONLY:
        op.execute(f"""
            CREATE FUNCTION {table}_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION '{table.upper()}_APPEND_ONLY: rows are immutable'
                    USING ERRCODE = 'P0001';
            END;
            $$;
        """)
        op.execute(f"""
            CREATE TRIGGER {table}_no_update_delete BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION {table}_append_only();
        """)
        op.execute(f"""
            CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION {table}_append_only();
        """)


def downgrade() -> None:
    # Downgrade is only permitted on the validated test database (env.py guard).
    for table in APPEND_ONLY:
        op.execute(f"DROP TRIGGER IF EXISTS {table}_no_truncate ON {table}")
        op.execute(f"DROP TRIGGER IF EXISTS {table}_no_update_delete ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {table}_append_only()")
    op.drop_table("case_events")
    op.drop_table("case_context_snapshots")
    op.drop_index(
        "uq_case_assignments_current",
        table_name="case_assignments",
        postgresql_where=sa.text("supersedes_id IS NULL"),
    )
    op.drop_table("case_assignments")
    op.drop_index("ix_callback_cases_status", table_name="callback_cases")
    op.drop_index("ix_callback_cases_source_id", table_name="callback_cases")
    op.drop_index("ix_callback_cases_program_market", table_name="callback_cases")
    op.drop_index("ix_callback_cases_listing", table_name="callback_cases")
    op.drop_index("ix_callback_cases_external_reference_id", table_name="callback_cases")
    op.drop_table("callback_cases")
    op.drop_table("callback_requests")
    op.drop_index(
        "ix_outbox_events_unpublished",
        table_name="outbox_events",
        postgresql_where=sa.text("published_at IS NULL"),
    )
    op.drop_table("outbox_events")

"""Conversation runs (CP-04B; cp04-data-model.md §3, owner decision D4-04 of 2 Jan 2027).

Four additive tables:
- `conversation_workflow_snapshots`: the immutable compiled workflow a run executed. Never
  updated, never deleted.
- `survey_runs`: one execution of a pinned survey version. Clear columns hold ids, controlled
  codes and counters; customer content is in `protected_document`, encrypted with the run's own
  data key (ADR-018 pattern).
- `survey_run_events`: everything that happened in a run, accepted or rejected. Append-only.
- `response_revisions`: every version of each answer. Append-only: a correction is a new row.
No existing table, row, function or trigger is changed. No database, role or schema is created.
Development limitation (ADR-016): the shared credential can disable these triggers.

Revision ID: 0013
Revises: 0012
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APPEND_ONLY = ("conversation_workflow_snapshots", "survey_run_events", "response_revisions")


def upgrade() -> None:
    op.create_table(
        "conversation_workflow_snapshots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("survey_version_id", sa.Uuid(), nullable=False),
        sa.Column("program_version_id", sa.Uuid(), nullable=False),
        sa.Column("snapshot_schema_version", sa.SmallInteger(), nullable=False),
        sa.Column("compiler_version", sa.String(length=40), nullable=False),
        sa.Column("snapshot_hash", sa.String(length=64), nullable=False),
        sa.Column("definition_hash", sa.String(length=64), nullable=False),
        sa.Column("source_state", sa.String(length=8), nullable=False),
        sa.Column("test_only", sa.Boolean(), nullable=False),
        sa.Column("state_count", sa.Integer(), nullable=False),
        sa.Column("document", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "source_state IN ('FROZEN', 'DRAFT')",
            name=op.f("ck_conversation_workflow_snapshots_source_state"),
        ),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name=op.f("fk_conversation_workflow_snapshots_organisation_id_organisations"),
        ),
        sa.ForeignKeyConstraint(
            ["program_version_id"],
            ["program_versions.id"],
            name=op.f("fk_conversation_workflow_snapshots_program_version_id_program_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["survey_version_id"],
            ["survey_versions.id"],
            name=op.f("fk_conversation_workflow_snapshots_survey_version_id_survey_versions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_conversation_workflow_snapshots")),
        sa.UniqueConstraint(
            "survey_version_id",
            "program_version_id",
            "snapshot_schema_version",
            "compiler_version",
            "definition_hash",
            name="uq_conversation_workflow_snapshots_source",
        ),
    )
    op.create_index(
        "ix_conversation_workflow_snapshots_snapshot_hash",
        "conversation_workflow_snapshots",
        ["snapshot_hash"],
        unique=False,
    )
    op.create_table(
        "survey_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("run_kind", sa.String(length=12), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=True),
        sa.Column("assignment_id", sa.Uuid(), nullable=True),
        sa.Column("attempt_id", sa.Uuid(), nullable=True),
        sa.Column("survey_version_id", sa.Uuid(), nullable=False),
        sa.Column("program_version_id", sa.Uuid(), nullable=False),
        sa.Column("snapshot_id", sa.Uuid(), nullable=False),
        sa.Column("snapshot_hash", sa.String(length=64), nullable=False),
        sa.Column("configuration_hash", sa.String(length=64), nullable=True),
        sa.Column("channel", sa.String(length=20), nullable=False),
        sa.Column("requested_delivery_mode", sa.String(length=16), nullable=False),
        sa.Column("delivery_mode", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("conversation_disposition", sa.String(length=32), nullable=False),
        sa.Column("end_reason", sa.String(length=40), nullable=True),
        sa.Column("failure_code", sa.String(length=40), nullable=True),
        sa.Column("verification_status", sa.String(length=16), nullable=False),
        sa.Column("evidence_status", sa.String(length=32), nullable=False),
        sa.Column("mandatory_declined_count", sa.Integer(), nullable=False),
        sa.Column("unresolved_count", sa.Integer(), nullable=False),
        sa.Column("current_state_id", sa.String(length=200), nullable=True),
        sa.Column("state_version", sa.Integer(), nullable=False),
        sa.Column("event_seq", sa.Integer(), nullable=False),
        sa.Column("version_unavailable_during_run", sa.Boolean(), nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False),
        sa.Column("test_only", sa.Boolean(), nullable=False),
        sa.Column("state_document", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("protected_document", sa.LargeBinary(), nullable=True),
        sa.Column("kek_id", sa.String(length=32), nullable=False),
        sa.Column("wrapped_dek", sa.LargeBinary(), nullable=False),
        sa.Column("aad_version", sa.Integer(), nullable=False),
        sa.Column("client_request_id", sa.Uuid(), nullable=True),
        sa.Column("request_hash", sa.String(length=64), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(run_kind = 'PLAYGROUND' AND case_id IS NULL AND assignment_id IS NULL AND attempt_id IS NULL AND protected_document IS NOT NULL) OR (run_kind = 'ATTEMPT' AND case_id IS NOT NULL AND assignment_id IS NOT NULL)",
            name=op.f("ck_survey_runs_kind_links"),
        ),
        sa.CheckConstraint(
            "(status IN ('NOT_STARTED', 'IN_PROGRESS')) = (ended_at IS NULL) AND (ended_at IS NULL) = (end_reason IS NULL)",
            name=op.f("ck_survey_runs_ended"),
        ),
        sa.CheckConstraint("channel IN ('TEXT_SIMULATION')", name=op.f("ck_survey_runs_channel")),
        sa.CheckConstraint(
            "conversation_disposition IN ('NOT_STARTED', 'COMPLETED', 'WRONG_PERSON', 'REFUSED', 'CALLBACK_REQUESTED', 'UNRESPONSIVE', 'IDENTITY_UNVERIFIED', 'UNSUPPORTED_LANGUAGE', 'INCOMPLETE')",
            name=op.f("ck_survey_runs_conversation_disposition"),
        ),
        sa.CheckConstraint(
            "delivery_mode IN ('STEP_BY_STEP', 'FULL_WORKFLOW', 'HYBRID')",
            name=op.f("ck_survey_runs_delivery_mode"),
        ),
        sa.CheckConstraint(
            "evidence_status IN ('NOT_REQUIRED', 'NOT_AVAILABLE_IN_SIMULATION')",
            name=op.f("ck_survey_runs_evidence_status"),
        ),
        sa.CheckConstraint(
            "requested_delivery_mode IN ('STEP_BY_STEP', 'FULL_WORKFLOW', 'HYBRID')",
            name=op.f("ck_survey_runs_requested_delivery_mode"),
        ),
        sa.CheckConstraint(
            "run_kind IN ('PLAYGROUND', 'ATTEMPT')", name=op.f("ck_survey_runs_run_kind")
        ),
        sa.CheckConstraint(
            "status IN ('NOT_STARTED', 'IN_PROGRESS', 'COMPLETE', 'INCOMPLETE', 'UNVERIFIABLE')",
            name=op.f("ck_survey_runs_status"),
        ),
        sa.CheckConstraint(
            "verification_status IN ('NOT_REQUIRED', 'NOT_EVALUATED', 'PASSED', 'FAILED')",
            name=op.f("ck_survey_runs_verification_status"),
        ),
        sa.ForeignKeyConstraint(
            ["assignment_id"],
            ["case_assignments.id"],
            name=op.f("fk_survey_runs_assignment_id_case_assignments"),
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id"],
            ["call_attempts.id"],
            name=op.f("fk_survey_runs_attempt_id_call_attempts"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["callback_cases.id"], name=op.f("fk_survey_runs_case_id_callback_cases")
        ),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name=op.f("fk_survey_runs_organisation_id_organisations"),
        ),
        sa.ForeignKeyConstraint(
            ["program_version_id"],
            ["program_versions.id"],
            name=op.f("fk_survey_runs_program_version_id_program_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id"],
            ["conversation_workflow_snapshots.id"],
            name=op.f("fk_survey_runs_snapshot_id_conversation_workflow_snapshots"),
        ),
        sa.ForeignKeyConstraint(
            ["survey_version_id"],
            ["survey_versions.id"],
            name=op.f("fk_survey_runs_survey_version_id_survey_versions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_survey_runs")),
    )
    op.create_index(
        "ix_survey_runs_case_id",
        "survey_runs",
        ["case_id"],
        unique=False,
        postgresql_where=sa.text("case_id IS NOT NULL"),
    )
    op.create_index(
        "ix_survey_runs_created_by_created_at",
        "survey_runs",
        ["created_by", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_survey_runs_organisation_id_created_at",
        "survey_runs",
        ["organisation_id", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_survey_runs_survey_version_id", "survey_runs", ["survey_version_id"], unique=False
    )
    op.create_index(
        "uq_survey_runs_attempt_id",
        "survey_runs",
        ["attempt_id"],
        unique=True,
        postgresql_where=sa.text("attempt_id IS NOT NULL"),
    )
    op.create_index(
        "uq_survey_runs_client_request",
        "survey_runs",
        ["created_by", "client_request_id"],
        unique=True,
        postgresql_where=sa.text("client_request_id IS NOT NULL"),
    )
    op.create_table(
        "survey_run_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=40), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_kind", sa.String(length=12), nullable=False),
        sa.Column("state_from", sa.String(length=200), nullable=True),
        sa.Column("state_to", sa.String(length=200), nullable=True),
        sa.Column("state_version_after", sa.Integer(), nullable=False),
        sa.Column("tool_name", sa.String(length=64), nullable=True),
        sa.Column("call_id", sa.String(length=128), nullable=True),
        sa.Column("idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("arguments_hash", sa.String(length=64), nullable=True),
        sa.Column("result", sa.String(length=12), nullable=True),
        sa.Column("result_code", sa.String(length=48), nullable=True),
        sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("protected_details", sa.LargeBinary(), nullable=True),
        sa.CheckConstraint(
            "actor_kind IN ('SYSTEM', 'AGENT', 'OPERATOR', 'CHANNEL')",
            name=op.f("ck_survey_run_events_actor_kind"),
        ),
        sa.CheckConstraint(
            "result IS NULL OR result IN ('ACCEPTED', 'REJECTED')",
            name=op.f("ck_survey_run_events_result"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["survey_runs.id"], name=op.f("fk_survey_run_events_run_id_survey_runs")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_survey_run_events")),
        sa.UniqueConstraint("run_id", "seq", name=op.f("uq_survey_run_events_run_id_seq")),
    )
    op.create_index(
        "uq_survey_run_events_idempotency_key",
        "survey_run_events",
        ["run_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_table(
        "response_revisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("question_key", sa.String(length=140), nullable=False),
        sa.Column("state_id", sa.String(length=200), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("answer_status", sa.String(length=16), nullable=False),
        sa.Column("answer_type", sa.String(length=16), nullable=False),
        sa.Column("applicability", sa.String(length=16), nullable=False),
        sa.Column("applicability_cause", sa.String(length=32), nullable=True),
        sa.Column("evidence_status", sa.String(length=32), nullable=False),
        sa.Column("revision_reason", sa.String(length=32), nullable=False),
        sa.Column("supersedes_revision_id", sa.Uuid(), nullable=True),
        sa.Column("source_event_id", sa.Uuid(), nullable=False),
        sa.Column("answer_document", sa.LargeBinary(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "answer_status IN ('ANSWERED', 'DECLINED', 'UNCLEAR', 'NOT_APPLICABLE')",
            name=op.f("ck_response_revisions_answer_status"),
        ),
        sa.CheckConstraint(
            "applicability IN ('APPLIES', 'DOES_NOT_APPLY', 'UNRESOLVED')",
            name=op.f("ck_response_revisions_applicability"),
        ),
        sa.CheckConstraint(
            "evidence_status IN ('NOT_REQUIRED', 'NOT_AVAILABLE_IN_SIMULATION')",
            name=op.f("ck_response_revisions_evidence_status"),
        ),
        sa.CheckConstraint(
            "revision_reason IN ('INITIAL', 'CUSTOMER_CORRECTION', 'CONFIRMED_AFTER_LOW_CONFIDENCE', 'NO_LONGER_APPLICABLE', 'APPLICABILITY_RECORDED')",
            name=op.f("ck_response_revisions_revision_reason"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["survey_runs.id"], name=op.f("fk_response_revisions_run_id_survey_runs")
        ),
        sa.ForeignKeyConstraint(
            ["source_event_id"],
            ["survey_run_events.id"],
            name=op.f("fk_response_revisions_source_event_id_survey_run_events"),
        ),
        sa.ForeignKeyConstraint(
            ["supersedes_revision_id"],
            ["response_revisions.id"],
            name=op.f("fk_response_revisions_supersedes_revision_id_response_revisions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_response_revisions")),
        sa.UniqueConstraint(
            "run_id",
            "question_key",
            "revision_no",
            name=op.f("uq_response_revisions_run_id_question_key_revision_no"),
        ),
    )
    op.create_index(
        "uq_response_revisions_supersedes",
        "response_revisions",
        ["supersedes_revision_id"],
        unique=True,
        postgresql_where=sa.text("supersedes_revision_id IS NOT NULL"),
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
    op.drop_index(
        "uq_response_revisions_supersedes",
        table_name="response_revisions",
        postgresql_where=sa.text("supersedes_revision_id IS NOT NULL"),
    )
    op.drop_table("response_revisions")
    op.drop_index(
        "uq_survey_run_events_idempotency_key",
        table_name="survey_run_events",
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.drop_table("survey_run_events")
    op.drop_index(
        "uq_survey_runs_client_request",
        table_name="survey_runs",
        postgresql_where=sa.text("client_request_id IS NOT NULL"),
    )
    op.drop_index(
        "uq_survey_runs_attempt_id",
        table_name="survey_runs",
        postgresql_where=sa.text("attempt_id IS NOT NULL"),
    )
    op.drop_index("ix_survey_runs_survey_version_id", table_name="survey_runs")
    op.drop_index("ix_survey_runs_organisation_id_created_at", table_name="survey_runs")
    op.drop_index("ix_survey_runs_created_by_created_at", table_name="survey_runs")
    op.drop_index(
        "ix_survey_runs_case_id",
        table_name="survey_runs",
        postgresql_where=sa.text("case_id IS NOT NULL"),
    )
    op.drop_table("survey_runs")
    op.drop_index(
        "ix_conversation_workflow_snapshots_snapshot_hash",
        table_name="conversation_workflow_snapshots",
    )
    op.drop_table("conversation_workflow_snapshots")

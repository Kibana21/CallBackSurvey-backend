"""Minimal configuration model: programs, surveys, assignment rules as versioned JSON documents.

CP-02C; ADR-017; CP00-048. Version content is immutable once it leaves DRAFT; only the
state-machines.md §7 lifecycle transitions are permitted; versions are never deleted.
Development limitation (ADR-016): the shared credential can disable these triggers.

Revision ID: 0007
Revises: 0006
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = "('DRAFT', 'STAGING', 'PENDING_APPROVAL', 'APPROVED', 'ACTIVE', 'SUPERSEDED', 'ARCHIVED')"
TRANSITIONS = """(
    ('DRAFT','STAGING'), ('STAGING','PENDING_APPROVAL'), ('STAGING','DRAFT'),
    ('PENDING_APPROVAL','APPROVED'), ('PENDING_APPROVAL','DRAFT'), ('APPROVED','ACTIVE'),
    ('ACTIVE','SUPERSEDED'), ('ACTIVE','ARCHIVED'), ('SUPERSEDED','ARCHIVED'),
    ('APPROVED','ARCHIVED')
)"""
GUARDED = {
    "program_versions": "program_id, version_no, test_only, manual_intake_allowed, input_schema, "
    "classification_map, input_schema_hash, content_hash",
    "survey_versions": "survey_id, version_no, title, content_hash, definition_document, "
    "definition_hash",
    "assignment_rule_versions": "program_version_id, version_no, rule_schema_version, "
    "rule_document, content_hash",
}


def _timestamps() -> list[sa.Column[object]]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "programs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("program_code", sa.String(64), nullable=False),
        sa.Column("market_code", sa.String(2), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name="fk_programs_organisation_id_organisations",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_programs"),
        sa.UniqueConstraint(
            "organisation_id",
            "program_code",
            "market_code",
            name="uq_programs_organisation_id_program_code_market_code",
        ),
    )
    op.create_table(
        "program_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("program_id", sa.Uuid(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("test_only", sa.Boolean(), nullable=False),
        sa.Column("manual_intake_allowed", sa.Boolean(), nullable=False),
        sa.Column("input_schema", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("classification_map", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("input_schema_hash", sa.String(64), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        *_timestamps(),
        sa.CheckConstraint(f"state IN {STATES}", name="ck_program_versions_state"),
        sa.ForeignKeyConstraint(
            ["program_id"], ["programs.id"], name="fk_program_versions_program_id_programs"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_program_versions"),
        sa.UniqueConstraint(
            "program_id", "version_no", name="uq_program_versions_program_id_version_no"
        ),
    )
    op.create_index(
        "uq_program_versions_one_active",
        "program_versions",
        ["program_id"],
        unique=True,
        postgresql_where=sa.text("state = 'ACTIVE'"),
    )
    op.create_table(
        "surveys",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("survey_code", sa.String(64), nullable=False),
        sa.Column("market_code", sa.String(2), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name="fk_surveys_organisation_id_organisations",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_surveys"),
        sa.UniqueConstraint(
            "organisation_id",
            "survey_code",
            "market_code",
            name="uq_surveys_organisation_id_survey_code_market_code",
        ),
    )
    op.create_table(
        "survey_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("survey_id", sa.Uuid(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("definition_document", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("definition_hash", sa.String(64), nullable=True),
        *_timestamps(),
        sa.CheckConstraint(f"state IN {STATES}", name="ck_survey_versions_state"),
        sa.CheckConstraint(
            "(definition_document IS NULL) = (definition_hash IS NULL)",
            name="ck_survey_versions_definition_pair",
        ),
        sa.ForeignKeyConstraint(
            ["survey_id"], ["surveys.id"], name="fk_survey_versions_survey_id_surveys"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_survey_versions"),
        sa.UniqueConstraint(
            "survey_id", "version_no", name="uq_survey_versions_survey_id_version_no"
        ),
    )
    op.create_index(
        "uq_survey_versions_one_active",
        "survey_versions",
        ["survey_id"],
        unique=True,
        postgresql_where=sa.text("state = 'ACTIVE'"),
    )
    op.create_table(
        "assignment_rule_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("program_version_id", sa.Uuid(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("rule_schema_version", sa.Integer(), nullable=False),
        sa.Column("rule_document", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        *_timestamps(),
        sa.CheckConstraint(f"state IN {STATES}", name="ck_assignment_rule_versions_state"),
        sa.ForeignKeyConstraint(
            ["program_version_id"],
            ["program_versions.id"],
            name="fk_assignment_rule_versions_program_version_id_program_versions",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_assignment_rule_versions"),
        sa.UniqueConstraint(
            "program_version_id",
            "version_no",
            name="uq_assignment_rule_versions_program_version_id_version_no",
        ),
    )
    op.create_index(
        "uq_assignment_rule_versions_one_active",
        "assignment_rule_versions",
        ["program_version_id"],
        unique=True,
        postgresql_where=sa.text("state = 'ACTIVE'"),
    )
    for table, cols in GUARDED.items():
        op.execute(f"""
            CREATE FUNCTION {table}_guard() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP IN ('DELETE', 'TRUNCATE') THEN
                    RAISE EXCEPTION 'CONFIG_VERSION_IMMUTABLE: versions are never deleted'
                        USING ERRCODE = 'P0001';
                END IF;
                IF OLD.state <> 'DRAFT' AND ROW({", ".join("NEW." + c.strip() for c in cols.split(","))}) IS DISTINCT FROM
                        ROW({", ".join("OLD." + c.strip() for c in cols.split(","))}) THEN
                    RAISE EXCEPTION 'CONFIG_VERSION_IMMUTABLE: content of a non-draft version'
                        USING ERRCODE = 'P0001';
                END IF;
                IF NEW.state <> OLD.state AND (OLD.state, NEW.state) NOT IN {TRANSITIONS} THEN
                    RAISE EXCEPTION 'CONFIG_VERSION_TRANSITION: % -> % not permitted',
                        OLD.state, NEW.state USING ERRCODE = 'P0001';
                END IF;
                RETURN NEW;
            END;
            $$;
        """)
        op.execute(f"""
            CREATE TRIGGER {table}_guard BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION {table}_guard();
        """)
        op.execute(f"""
            CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION {table}_guard();
        """)


def downgrade() -> None:
    # Downgrade is only permitted on the validated test database (env.py guard).
    for table in reversed(list(GUARDED)):
        op.execute(f"DROP TRIGGER IF EXISTS {table}_no_truncate ON {table}")
        op.execute(f"DROP TRIGGER IF EXISTS {table}_guard ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {table}_guard()")
    op.drop_index("uq_assignment_rule_versions_one_active", table_name="assignment_rule_versions")
    op.drop_table("assignment_rule_versions")
    op.drop_index("uq_survey_versions_one_active", table_name="survey_versions")
    op.drop_table("survey_versions")
    op.drop_table("surveys")
    op.drop_index("uq_program_versions_one_active", table_name="program_versions")
    op.drop_table("program_versions")
    op.drop_table("programs")

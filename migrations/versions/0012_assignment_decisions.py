"""Assignment decisions, test scenarios and survey-version holds (CP-03G; cp03-data-model.md §5).

- `assignment_rule_versions.test_scenarios` (guarded like the rule document).
- `case_assignments.reason_code` (supervisor's structured reason) and a unique index on
  `supersedes_id`: an assignment is replaced at most once, whatever two callers attempt.
- `assignment_decisions`: one append-only row per evaluation (intake, re-evaluation, manual
  selection). Neither JSON column holds a customer value.
- `configuration_version_holds`: at most one open hold per survey version; placement columns
  immutable, release columns writable once, never deleted.
No existing row is rewritten. No database, role or schema is created. Development limitation
(ADR-016): the shared credential can disable these triggers.

Revision ID: 0012
Revises: 0011
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BASE_TRANSITIONS = (
    "('DRAFT','STAGING'), ('DRAFT','ARCHIVED'), ('STAGING','PENDING_APPROVAL'), "
    "('STAGING','ARCHIVED'), ('PENDING_APPROVAL','APPROVED'), ('PENDING_APPROVAL','REJECTED'), "
    "('PENDING_APPROVAL','ARCHIVED'), ('APPROVED','ACTIVE'), ('APPROVED','ARCHIVED'), "
    "('ACTIVE','SUPERSEDED'), ('ACTIVE','ARCHIVED'), ('SUPERSEDED','ARCHIVED')"
)
RULES_0010 = (
    "program_version_id, version_no, rule_schema_version, rule_document, content_hash, "
    "based_on_version_id, change_note, hash_version, frozen_at, created_by"
)
RULES_0012 = RULES_0010 + ", test_scenarios"
HOLD_PLACED = "id, organisation_id, survey_version_id, reason_code, comment, placed_by, placed_at"


def _guard(table: str, cols: str, transitions: str) -> str:
    new = ", ".join("NEW." + c.strip() for c in cols.split(","))
    old = ", ".join("OLD." + c.strip() for c in cols.split(","))
    return f"""
        CREATE OR REPLACE FUNCTION {table}_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP IN ('DELETE', 'TRUNCATE') THEN
                RAISE EXCEPTION 'CONFIG_VERSION_IMMUTABLE: versions are never deleted'
                    USING ERRCODE = 'P0001';
            END IF;
            IF OLD.state <> 'DRAFT' AND ROW({new}) IS DISTINCT FROM ROW({old}) THEN
                RAISE EXCEPTION 'CONFIG_VERSION_IMMUTABLE: content of a non-draft version'
                    USING ERRCODE = 'P0001';
            END IF;
            IF NEW.state <> OLD.state AND (OLD.state, NEW.state) NOT IN {transitions} THEN
                RAISE EXCEPTION 'CONFIG_VERSION_TRANSITION: % -> % not permitted',
                    OLD.state, NEW.state USING ERRCODE = 'P0001';
            END IF;
            RETURN NEW;
        END;
        $$;
    """


def upgrade() -> None:
    op.add_column(
        "assignment_rule_versions",
        sa.Column(
            "test_scenarios",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.execute(_guard("assignment_rule_versions", RULES_0012, f"({BASE_TRANSITIONS})"))
    op.add_column("case_assignments", sa.Column("reason_code", sa.String(40), nullable=True))
    op.create_index(
        "uq_case_assignments_supersedes",
        "case_assignments",
        ["supersedes_id"],
        unique=True,
        postgresql_where=sa.text("supersedes_id IS NOT NULL"),
    )
    op.create_table(
        "configuration_version_holds",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("survey_version_id", sa.Uuid(), nullable=False),
        sa.Column("reason_code", sa.String(40), nullable=False),
        sa.Column("comment", sa.String(1000), nullable=False),
        sa.Column("placed_by", sa.String(128), nullable=False),
        sa.Column("placed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("released_by", sa.String(128), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("release_comment", sa.String(1000), nullable=True),
        sa.Column("correlation_id", sa.String(128), nullable=False),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name=op.f("fk_configuration_version_holds_organisation_id_organisations"),
        ),
        sa.ForeignKeyConstraint(
            ["survey_version_id"],
            ["survey_versions.id"],
            name=op.f("fk_configuration_version_holds_survey_version_id_survey_versions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_configuration_version_holds")),
    )
    op.create_index(
        "uq_configuration_version_holds_open",
        "configuration_version_holds",
        ["survey_version_id"],
        unique=True,
        postgresql_where=sa.text("released_at IS NULL"),
    )
    op.create_index(
        "ix_configuration_version_holds_survey_version_id",
        "configuration_version_holds",
        ["survey_version_id", "placed_at"],
    )
    new = ", ".join("NEW." + c for c in HOLD_PLACED.split(", "))
    old = ", ".join("OLD." + c for c in HOLD_PLACED.split(", "))
    op.execute(f"""
        CREATE FUNCTION configuration_version_holds_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.released_at IS NOT NULL THEN
                RAISE EXCEPTION 'CONFIG_HOLD_IMMUTABLE: the hold is already released'
                    USING ERRCODE = 'P0001';
            END IF;
            IF ROW({new}, NEW.correlation_id) IS DISTINCT FROM ROW({old}, OLD.correlation_id) THEN
                RAISE EXCEPTION 'CONFIG_HOLD_IMMUTABLE: placement is immutable'
                    USING ERRCODE = 'P0001';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER configuration_version_holds_guard
        BEFORE UPDATE ON configuration_version_holds
        FOR EACH ROW EXECUTE FUNCTION configuration_version_holds_guard();
    """)
    op.execute("""
        CREATE TRIGGER configuration_version_holds_no_delete
        BEFORE DELETE ON configuration_version_holds
        FOR EACH ROW EXECUTE FUNCTION configuration_append_only();
    """)
    op.execute("""
        CREATE TRIGGER configuration_version_holds_no_truncate
        BEFORE TRUNCATE ON configuration_version_holds
        FOR EACH STATEMENT EXECUTE FUNCTION configuration_append_only();
    """)
    op.create_table(
        "assignment_decisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("trigger", sa.String(20), nullable=False),
        sa.Column("program_version_id", sa.Uuid(), nullable=False),
        sa.Column("assignment_rule_version_id", sa.Uuid(), nullable=True),
        sa.Column("outcome", sa.String(12), nullable=False),
        sa.Column("basis", sa.String(32), nullable=True),
        sa.Column("pending_reason", sa.String(64), nullable=True),
        sa.Column("reason_code", sa.String(40), nullable=True),
        sa.Column("survey_version_id", sa.Uuid(), nullable=True),
        sa.Column("case_assignment_id", sa.Uuid(), nullable=True),
        sa.Column("actor_type", sa.String(16), nullable=False),
        sa.Column("actor_ref", sa.String(128), nullable=False),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("correlation_id", sa.String(128), nullable=False),
        sa.Column("summary", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("detail", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint(
            "trigger IN ('INTAKE', 'REEVALUATION', 'MANUAL_SELECTION')",
            name=op.f("ck_assignment_decisions_trigger"),
        ),
        sa.CheckConstraint(
            "outcome IN ('ASSIGNED', 'PENDING')", name=op.f("ck_assignment_decisions_outcome")
        ),
        sa.CheckConstraint(
            "(outcome = 'ASSIGNED') = (survey_version_id IS NOT NULL "
            "AND case_assignment_id IS NOT NULL)",
            name=op.f("ck_assignment_decisions_assigned"),
        ),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name=op.f("fk_assignment_decisions_organisation_id_organisations"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["callback_cases.id"],
            name=op.f("fk_assignment_decisions_case_id_callback_cases"),
        ),
        sa.ForeignKeyConstraint(
            ["program_version_id"],
            ["program_versions.id"],
            name=op.f("fk_assignment_decisions_program_version_id_program_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["assignment_rule_version_id"],
            ["assignment_rule_versions.id"],
            name=op.f(
                "fk_assignment_decisions_assignment_rule_version_id_assignment_rule_versions"
            ),
        ),
        sa.ForeignKeyConstraint(
            ["survey_version_id"],
            ["survey_versions.id"],
            name=op.f("fk_assignment_decisions_survey_version_id_survey_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["case_assignment_id"],
            ["case_assignments.id"],
            name=op.f("fk_assignment_decisions_case_assignment_id_case_assignments"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_assignment_decisions")),
        sa.UniqueConstraint(
            "case_id", "sequence", name=op.f("uq_assignment_decisions_case_id_sequence")
        ),
    )
    op.execute("""
        CREATE TRIGGER assignment_decisions_append_only
        BEFORE UPDATE OR DELETE ON assignment_decisions
        FOR EACH ROW EXECUTE FUNCTION configuration_append_only();
    """)
    op.execute("""
        CREATE TRIGGER assignment_decisions_no_truncate
        BEFORE TRUNCATE ON assignment_decisions
        FOR EACH STATEMENT EXECUTE FUNCTION configuration_append_only();
    """)


def downgrade() -> None:
    # Downgrade is only permitted on the validated test database (env.py guard).
    op.execute("DROP TRIGGER IF EXISTS assignment_decisions_no_truncate ON assignment_decisions")
    op.execute("DROP TRIGGER IF EXISTS assignment_decisions_append_only ON assignment_decisions")
    op.drop_table("assignment_decisions")
    for trigger in ("no_truncate", "no_delete", "guard"):
        op.execute(
            f"DROP TRIGGER IF EXISTS configuration_version_holds_{trigger} "
            "ON configuration_version_holds"
        )
    op.execute("DROP FUNCTION IF EXISTS configuration_version_holds_guard()")
    op.drop_index(
        "ix_configuration_version_holds_survey_version_id",
        table_name="configuration_version_holds",
    )
    op.drop_index("uq_configuration_version_holds_open", table_name="configuration_version_holds")
    op.drop_table("configuration_version_holds")
    op.drop_index("uq_case_assignments_supersedes", table_name="case_assignments")
    op.drop_column("case_assignments", "reason_code")
    op.execute(_guard("assignment_rule_versions", RULES_0010, f"({BASE_TRANSITIONS})"))
    op.drop_column("assignment_rule_versions", "test_scenarios")

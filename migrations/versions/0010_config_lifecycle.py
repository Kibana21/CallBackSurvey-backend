"""Configuration lifecycle (CP-03B; cp03-data-model.md §2-§5; configuration-authoring.md §2).

- Authoring columns on the three CP-02 version tables; `program_versions.program_document`.
- States REJECTED and WITHDRAWN; guard functions replaced with the §2.2 transition table
  (a frozen version never returns to DRAFT); extended guarded columns.
- One DRAFT and one candidate (STAGING / PENDING_APPROVAL / APPROVED) per parent.
- `program_versions.test_only` must be true in CP-03 (owner direction, 1 Jan 2027).
- Governance tables: authors, reviews (with release evidence), lifecycle events.

No CP-02 row is rewritten apart from column defaults. Development limitation (ADR-016): the
shared credential can disable these triggers.

Revision ID: 0010
Revises: 0009
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_STATES = (
    "('DRAFT', 'STAGING', 'PENDING_APPROVAL', 'APPROVED', 'ACTIVE', 'SUPERSEDED', 'ARCHIVED')"
)
NEW_STATES = (
    "('DRAFT', 'STAGING', 'PENDING_APPROVAL', 'APPROVED', 'ACTIVE', 'SUPERSEDED', "
    "'REJECTED', 'WITHDRAWN', 'ARCHIVED')"
)
OLD_TRANSITIONS = """(
    ('DRAFT','STAGING'), ('STAGING','PENDING_APPROVAL'), ('STAGING','DRAFT'),
    ('PENDING_APPROVAL','APPROVED'), ('PENDING_APPROVAL','DRAFT'), ('APPROVED','ACTIVE'),
    ('ACTIVE','SUPERSEDED'), ('ACTIVE','ARCHIVED'), ('SUPERSEDED','ARCHIVED'),
    ('APPROVED','ARCHIVED')
)"""
BASE_TRANSITIONS = (
    "('DRAFT','STAGING'), ('DRAFT','ARCHIVED'), ('STAGING','PENDING_APPROVAL'), "
    "('STAGING','ARCHIVED'), ('PENDING_APPROVAL','APPROVED'), ('PENDING_APPROVAL','REJECTED'), "
    "('PENDING_APPROVAL','ARCHIVED'), ('APPROVED','ACTIVE'), ('APPROVED','ARCHIVED'), "
    "('ACTIVE','SUPERSEDED'), ('ACTIVE','ARCHIVED'), ('SUPERSEDED','ARCHIVED')"
)
SURVEY_ONLY = ", ('ACTIVE','WITHDRAWN'), ('SUPERSEDED','WITHDRAWN')"
COMMON_GUARDED = "based_on_version_id, change_note, hash_version, frozen_at, created_by"
OLD_GUARDED = {
    "program_versions": "program_id, version_no, test_only, manual_intake_allowed, input_schema, "
    "classification_map, input_schema_hash, content_hash",
    "survey_versions": "survey_id, version_no, title, content_hash, definition_document, "
    "definition_hash",
    "assignment_rule_versions": "program_version_id, version_no, rule_schema_version, "
    "rule_document, content_hash",
}
NEW_GUARDED = {
    "program_versions": OLD_GUARDED["program_versions"] + ", program_document, " + COMMON_GUARDED,
    "survey_versions": OLD_GUARDED["survey_versions"] + ", " + COMMON_GUARDED,
    "assignment_rule_versions": OLD_GUARDED["assignment_rule_versions"] + ", " + COMMON_GUARDED,
}
PARENT = {
    "program_versions": "program_id",
    "survey_versions": "survey_id",
    "assignment_rule_versions": "program_version_id",
}
ARTEFACT_TYPES = (
    "('PROGRAM', 'QUESTION_MODULE', 'CONVERSATION_PROFILE', 'SURVEY', 'ASSIGNMENT_RULE_SET')"
)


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


def _state_check(table: str, states: str) -> None:
    """Replace the state check whatever its generated name is (naming-convention prefix)."""
    bind = op.get_bind()
    names = [
        r[0]
        for r in bind.execute(
            sa.text(
                "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass(:t) "
                "AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%state%DRAFT%'"
            ),
            {"t": table},
        )
    ]
    for name in names:
        op.execute(f'ALTER TABLE {table} DROP CONSTRAINT "{name}"')
    name = names[0] if names else f"ck_{table}_state"
    op.execute(f'ALTER TABLE {table} ADD CONSTRAINT "{name}" CHECK (state IN {states})')


def upgrade() -> None:
    bind = op.get_bind()
    # Pre-flight: no version may sit in a state whose only exit is being removed mid-way.
    for table in PARENT:
        stuck = bind.execute(
            sa.text(f"SELECT count(*) FROM {table} WHERE state = 'STAGING'")  # noqa: S608
        ).scalar_one()
        if stuck:
            raise RuntimeError(f"0010 pre-flight: {table} has versions resting in STAGING")
        dup = bind.execute(
            sa.text(
                f"SELECT count(*) FROM (SELECT {PARENT[table]} FROM {table} "  # noqa: S608
                "WHERE state IN ('STAGING','PENDING_APPROVAL','APPROVED') "
                f"GROUP BY {PARENT[table]} HAVING count(*) > 1) d"
            )
        ).scalar_one()
        if dup:
            raise RuntimeError(f"0010 pre-flight: {table} has more than one candidate version")
    not_test = bind.execute(
        sa.text("SELECT count(*) FROM program_versions WHERE test_only IS NOT TRUE")
    ).scalar_one()
    if not_test:
        raise RuntimeError("0010 pre-flight: program_versions.test_only must be true")

    for table, parent in PARENT.items():
        op.add_column(
            table, sa.Column("row_version", sa.Integer(), server_default="0", nullable=False)
        )
        op.add_column(
            table,
            sa.Column("created_by", sa.String(128), server_default="system:seed", nullable=False),
        )
        op.add_column(
            table,
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )
        op.add_column(
            table,
            sa.Column("updated_by", sa.String(128), server_default="system:seed", nullable=False),
        )
        op.add_column(table, sa.Column("based_on_version_id", sa.Uuid(), nullable=True))
        op.add_column(table, sa.Column("change_note", sa.String(1000), nullable=True))
        op.add_column(
            table, sa.Column("hash_version", sa.SmallInteger(), server_default="1", nullable=False)
        )
        op.add_column(table, sa.Column("frozen_at", sa.DateTime(timezone=True), nullable=True))
        op.execute(f"UPDATE {table} SET updated_at = created_at")  # noqa: S608
        op.create_foreign_key(f"fk_{table}_based_on", table, table, ["based_on_version_id"], ["id"])
        op.create_index(
            f"uq_{table}_one_draft",
            table,
            [parent],
            unique=True,
            postgresql_where=sa.text("state = 'DRAFT'"),
        )
        op.create_index(
            f"uq_{table}_one_candidate",
            table,
            [parent],
            unique=True,
            postgresql_where=sa.text("state IN ('STAGING', 'PENDING_APPROVAL', 'APPROVED')"),
        )
        _state_check(table, NEW_STATES)
    op.add_column(
        "program_versions",
        sa.Column(
            "program_document",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("""'{"derived_facts": []}'::jsonb"""),
            nullable=False,
        ),
    )
    op.execute(
        "ALTER TABLE program_versions ADD CONSTRAINT ck_program_versions_test_only CHECK (test_only)"
    )
    for table, cols in NEW_GUARDED.items():
        transitions = BASE_TRANSITIONS + (SURVEY_ONLY if table == "survey_versions" else "")
        op.execute(_guard(table, cols, f"({transitions})"))

    op.create_table(
        "configuration_version_authors",
        sa.Column("artefact_type", sa.String(24), nullable=False),
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("actor_ref", sa.String(128), nullable=False),
        sa.Column("first_saved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_saved_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            f"artefact_type IN {ARTEFACT_TYPES}",
            name="ck_configuration_version_authors_artefact_type",
        ),
        sa.PrimaryKeyConstraint(
            "artefact_type", "version_id", "actor_ref", name="pk_configuration_version_authors"
        ),
    )
    op.create_table(
        "configuration_reviews",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("artefact_type", sa.String(24), nullable=False),
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("bundle_id", sa.Uuid(), nullable=True),
        sa.Column("market_code", sa.String(2), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("submitted_by", sa.String(128), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("change_note", sa.String(1000), nullable=False),
        sa.Column("decision", sa.String(12), nullable=True),
        sa.Column("decided_by", sa.String(128), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_comment", sa.String(1000), nullable=True),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint(
            f"artefact_type IN {ARTEFACT_TYPES}", name="ck_configuration_reviews_artefact_type"
        ),
        sa.CheckConstraint(
            "decision IS NULL OR decision IN ('APPROVED', 'REJECTED', 'CANCELLED')",
            name="ck_configuration_reviews_decision",
        ),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name="fk_configuration_reviews_organisation_id_organisations",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_configuration_reviews"),
    )
    op.create_index(
        "uq_configuration_reviews_one_open",
        "configuration_reviews",
        ["artefact_type", "version_id"],
        unique=True,
        postgresql_where=sa.text("decision IS NULL"),
    )
    op.create_index(
        "ix_configuration_reviews_submitted_at",
        "configuration_reviews",
        ["organisation_id", "submitted_at", "id"],
    )
    op.create_table(
        "configuration_lifecycle_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("artefact_type", sa.String(24), nullable=False),
        sa.Column("artefact_id", sa.Uuid(), nullable=False),
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("from_state", sa.String(20), nullable=True),
        sa.Column("to_state", sa.String(20), nullable=False),
        sa.Column("command", sa.String(24), nullable=False),
        sa.Column("actor_type", sa.String(12), nullable=False),
        sa.Column("actor_ref", sa.String(128), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("correlation_id", sa.String(128), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=True),
        sa.Column("comment", sa.String(1000), nullable=True),
        sa.Column("reason_code", sa.String(40), nullable=True),
        sa.CheckConstraint(
            f"artefact_type IN {ARTEFACT_TYPES}",
            name="ck_configuration_lifecycle_events_artefact_type",
        ),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name="fk_configuration_lifecycle_events_organisation_id_organisations",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_configuration_lifecycle_events"),
        sa.UniqueConstraint("seq", name="uq_configuration_lifecycle_events_seq"),
    )
    op.create_index(
        "ix_configuration_lifecycle_events_version_id_seq",
        "configuration_lifecycle_events",
        ["version_id", "seq"],
    )
    op.execute("""
        CREATE FUNCTION configuration_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'CONFIG_APPEND_ONLY: % on % is not permitted', TG_OP, TG_TABLE_NAME
                USING ERRCODE = 'P0001';
        END;
        $$;
    """)
    op.execute("""
        CREATE FUNCTION configuration_reviews_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.decision IS NOT NULL THEN
                RAISE EXCEPTION 'CONFIG_REVIEW_IMMUTABLE: the review is already decided'
                    USING ERRCODE = 'P0001';
            END IF;
            IF ROW(NEW.id, NEW.organisation_id, NEW.artefact_type, NEW.version_id, NEW.bundle_id,
                   NEW.market_code, NEW.content_hash, NEW.submitted_by, NEW.submitted_at,
                   NEW.change_note, NEW.evidence)
               IS DISTINCT FROM
               ROW(OLD.id, OLD.organisation_id, OLD.artefact_type, OLD.version_id, OLD.bundle_id,
                   OLD.market_code, OLD.content_hash, OLD.submitted_by, OLD.submitted_at,
                   OLD.change_note, OLD.evidence) THEN
                RAISE EXCEPTION 'CONFIG_REVIEW_IMMUTABLE: submission and evidence are immutable'
                    USING ERRCODE = 'P0001';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER configuration_lifecycle_events_append_only
        BEFORE UPDATE OR DELETE ON configuration_lifecycle_events
        FOR EACH ROW EXECUTE FUNCTION configuration_append_only();
    """)
    op.execute("""
        CREATE TRIGGER configuration_lifecycle_events_no_truncate
        BEFORE TRUNCATE ON configuration_lifecycle_events
        FOR EACH STATEMENT EXECUTE FUNCTION configuration_append_only();
    """)
    op.execute("""
        CREATE TRIGGER configuration_reviews_guard BEFORE UPDATE ON configuration_reviews
        FOR EACH ROW EXECUTE FUNCTION configuration_reviews_guard();
    """)
    op.execute("""
        CREATE TRIGGER configuration_reviews_no_delete
        BEFORE DELETE ON configuration_reviews
        FOR EACH ROW EXECUTE FUNCTION configuration_append_only();
    """)
    op.execute("""
        CREATE TRIGGER configuration_reviews_no_truncate
        BEFORE TRUNCATE ON configuration_reviews
        FOR EACH STATEMENT EXECUTE FUNCTION configuration_append_only();
    """)
    op.execute("""
        CREATE TRIGGER configuration_version_authors_no_delete
        BEFORE DELETE ON configuration_version_authors
        FOR EACH ROW EXECUTE FUNCTION configuration_append_only();
    """)

    op.execute("""
        CREATE FUNCTION configuration_version_state(p_type text, p_id uuid) RETURNS text
        LANGUAGE plpgsql STABLE AS $$
        DECLARE v_state text;
        BEGIN
            IF p_type = 'PROGRAM' THEN
                SELECT state INTO v_state FROM program_versions WHERE id = p_id;
            ELSIF p_type = 'SURVEY' THEN
                SELECT state INTO v_state FROM survey_versions WHERE id = p_id;
            ELSIF p_type = 'ASSIGNMENT_RULE_SET' THEN
                SELECT state INTO v_state FROM assignment_rule_versions WHERE id = p_id;
            END IF;
            RETURN v_state;  -- NULL: no such version (module and profile tables arrive in 0011)
        END;
        $$;
    """)
    op.execute("""
        CREATE FUNCTION configuration_version_authors_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND ROW(NEW.artefact_type, NEW.version_id, NEW.actor_ref,
                    NEW.first_saved_at) IS DISTINCT FROM ROW(OLD.artefact_type, OLD.version_id,
                    OLD.actor_ref, OLD.first_saved_at) THEN
                RAISE EXCEPTION 'CONFIG_AUTHORS_IMMUTABLE: only last_saved_at may change'
                    USING ERRCODE = 'P0001';
            END IF;
            IF configuration_version_state(NEW.artefact_type, NEW.version_id)
                    IS DISTINCT FROM 'DRAFT' THEN
                RAISE EXCEPTION 'CONFIG_AUTHORS_IMMUTABLE: authorship changes only while DRAFT'
                    USING ERRCODE = 'P0001';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE FUNCTION configuration_version_ref_check() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF configuration_version_state(NEW.artefact_type, NEW.version_id) IS NULL THEN
                RAISE EXCEPTION 'CONFIG_VERSION_MISSING: % % does not exist',
                    NEW.artefact_type, NEW.version_id USING ERRCODE = 'P0001';
            END IF;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER configuration_version_authors_guard
        BEFORE INSERT OR UPDATE ON configuration_version_authors
        FOR EACH ROW EXECUTE FUNCTION configuration_version_authors_guard();
    """)
    for table in ("configuration_reviews", "configuration_lifecycle_events"):
        op.execute(f"""
            CREATE CONSTRAINT TRIGGER {table}_version_ref AFTER INSERT ON {table}
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION configuration_version_ref_check();
        """)


def downgrade() -> None:
    # Downgrade is only permitted on the validated test database (env.py guard).
    for trigger, table in (
        ("configuration_lifecycle_events_version_ref", "configuration_lifecycle_events"),
        ("configuration_reviews_version_ref", "configuration_reviews"),
        ("configuration_version_authors_guard", "configuration_version_authors"),
        ("configuration_version_authors_no_delete", "configuration_version_authors"),
        ("configuration_reviews_no_truncate", "configuration_reviews"),
        ("configuration_reviews_no_delete", "configuration_reviews"),
        ("configuration_reviews_guard", "configuration_reviews"),
        ("configuration_lifecycle_events_no_truncate", "configuration_lifecycle_events"),
        ("configuration_lifecycle_events_append_only", "configuration_lifecycle_events"),
    ):
        op.execute(f"DROP TRIGGER IF EXISTS {trigger} ON {table}")
    op.execute("DROP FUNCTION IF EXISTS configuration_version_ref_check()")
    op.execute("DROP FUNCTION IF EXISTS configuration_version_authors_guard()")
    op.execute("DROP FUNCTION IF EXISTS configuration_version_state(text, uuid)")
    op.execute("DROP FUNCTION IF EXISTS configuration_reviews_guard()")
    op.execute("DROP FUNCTION IF EXISTS configuration_append_only()")
    op.drop_table("configuration_lifecycle_events")
    op.drop_table("configuration_reviews")
    op.drop_table("configuration_version_authors")
    for table, cols in OLD_GUARDED.items():
        op.execute(_guard(table, cols, OLD_TRANSITIONS))
    op.execute("ALTER TABLE program_versions DROP CONSTRAINT ck_program_versions_test_only")
    op.drop_column("program_versions", "program_document")
    for table in PARENT:
        _state_check(table, OLD_STATES)
        op.drop_index(f"uq_{table}_one_candidate", table_name=table)
        op.drop_index(f"uq_{table}_one_draft", table_name=table)
        op.drop_constraint(f"fk_{table}_based_on", table, type_="foreignkey")
        for col in (
            "frozen_at",
            "hash_version",
            "change_note",
            "based_on_version_id",
            "updated_by",
            "updated_at",
            "created_by",
            "row_version",
        ):
            op.drop_column(table, col)

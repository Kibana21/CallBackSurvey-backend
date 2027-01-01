"""Modules, conversation profiles and executable surveys (CP-03D/E; cp03-data-model.md §2-§5).

- `question_modules` / `question_module_versions`, `conversation_profiles` /
  `conversation_profile_versions`: versioned artefacts with the shared lifecycle guard.
- `survey_module_refs`: the pins of a survey version, writable only while that version is DRAFT.
- `surveys.title`; survey-version columns for the version-2 definition (schema version, pinned
  profile, input contract, `test_only`, drafting reference program); the definition/hash pair
  check applies from the moment a version is frozen (a draft holds an authoring document).
- `configuration_version_state` learns the two new version tables.
No CP-02 row is rewritten apart from column defaults and the title backfill. No database, role or
schema is created. Development limitation (ADR-016): the shared credential can disable triggers.

Revision ID: 0011
Revises: 0010
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = (
    "('DRAFT', 'STAGING', 'PENDING_APPROVAL', 'APPROVED', 'ACTIVE', 'SUPERSEDED', "
    "'REJECTED', 'WITHDRAWN', 'ARCHIVED')"
)
BASE_TRANSITIONS = (
    "('DRAFT','STAGING'), ('DRAFT','ARCHIVED'), ('STAGING','PENDING_APPROVAL'), "
    "('STAGING','ARCHIVED'), ('PENDING_APPROVAL','APPROVED'), ('PENDING_APPROVAL','REJECTED'), "
    "('PENDING_APPROVAL','ARCHIVED'), ('APPROVED','ACTIVE'), ('APPROVED','ARCHIVED'), "
    "('ACTIVE','SUPERSEDED'), ('ACTIVE','ARCHIVED'), ('SUPERSEDED','ARCHIVED')"
)
SURVEY_ONLY = ", ('ACTIVE','WITHDRAWN'), ('SUPERSEDED','WITHDRAWN')"
COMMON = "based_on_version_id, change_note, hash_version, frozen_at, created_by"
SURVEY_0010 = (
    "survey_id, version_no, title, content_hash, definition_document, definition_hash, " + COMMON
)
SURVEY_0011 = (
    SURVEY_0010
    + ", definition_schema_version, conversation_profile_version_id, input_contract, test_only"
)
NEW = {
    "question_module_versions": (
        "module_id",
        "question_modules",
        "module_id, version_no, kind, title, test_only, content_hash, definition_document, "
        "input_contract, " + COMMON,
    ),
    "conversation_profile_versions": (
        "profile_id",
        "conversation_profiles",
        "profile_id, version_no, title, test_only, content_hash, definition_document, " + COMMON,
    ),
}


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


def _version_state(with_new: bool) -> str:
    extra = (
        """
            ELSIF p_type = 'QUESTION_MODULE' THEN
                SELECT state INTO v_state FROM question_module_versions WHERE id = p_id;
            ELSIF p_type = 'CONVERSATION_PROFILE' THEN
                SELECT state INTO v_state FROM conversation_profile_versions WHERE id = p_id;"""
        if with_new
        else ""
    )
    # Fixed text only (no input): the two branches are constants of this migration.
    return f"""
        CREATE OR REPLACE FUNCTION configuration_version_state(p_type text, p_id uuid)
        RETURNS text LANGUAGE plpgsql STABLE AS $$
        DECLARE v_state text;
        BEGIN
            IF p_type = 'PROGRAM' THEN
                SELECT state INTO v_state FROM program_versions WHERE id = p_id;
            ELSIF p_type = 'SURVEY' THEN
                SELECT state INTO v_state FROM survey_versions WHERE id = p_id;
            ELSIF p_type = 'ASSIGNMENT_RULE_SET' THEN
                SELECT state INTO v_state FROM assignment_rule_versions WHERE id = p_id;{extra}
            END IF;
            RETURN v_state;
        END;
        $$;
    """  # noqa: S608


def _artefact(table: str, code: str) -> None:
    op.create_table(
        table,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column(code, sa.String(64), nullable=False),
        sa.Column("market_code", sa.String(2), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            name=f"fk_{table}_organisation_id_organisations",
        ),
        sa.PrimaryKeyConstraint("id", name=f"pk_{table}"),
        sa.UniqueConstraint(
            "organisation_id",
            code,
            "market_code",
            name=f"uq_{table}_code",
        ),
    )


def _versions(table: str, parent: str, parent_table: str, with_kind: bool) -> None:
    columns: list[sa.Column[object]] = [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(parent, sa.Uuid(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("test_only", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("definition_document", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("based_on_version_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("row_version", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_by", sa.String(128), server_default="system:seed", nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("updated_by", sa.String(128), server_default="system:seed", nullable=False),
        sa.Column("change_note", sa.String(1000), nullable=True),
        sa.Column("hash_version", sa.SmallInteger(), server_default="1", nullable=False),
        sa.Column("frozen_at", sa.DateTime(timezone=True), nullable=True),
    ]
    if with_kind:
        columns.insert(4, sa.Column("kind", sa.String(12), nullable=False))
        columns.insert(
            9, sa.Column("input_contract", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
        )
        columns.insert(10, sa.Column("reference_program_version_id", sa.Uuid(), nullable=True))
    constraints: list[sa.schema.SchemaItem] = [
        sa.CheckConstraint(f"state IN {STATES}", name=f"ck_{table}_state"),
        sa.CheckConstraint("test_only", name=f"ck_{table}_test_only"),
        sa.ForeignKeyConstraint([parent], [f"{parent_table}.id"], name=f"fk_{table}_{parent}"),
        sa.ForeignKeyConstraint(
            ["based_on_version_id"], [f"{table}.id"], name=f"fk_{table}_based_on"
        ),
        sa.PrimaryKeyConstraint("id", name=f"pk_{table}"),
        sa.UniqueConstraint(parent, "version_no", name=f"uq_{table}_{parent}_version_no"),
    ]
    if with_kind:
        constraints.append(
            sa.ForeignKeyConstraint(
                ["reference_program_version_id"],
                ["program_versions.id"],
                name=f"fk_{table}_reference_program",
            )
        )
        constraints.append(
            sa.CheckConstraint(
                "kind IN ('OPENING', 'IDENTITY', 'STANDARD', 'CONCLUSION')", name=f"ck_{table}_kind"
            )
        )
    op.create_table(table, *columns, *constraints)
    for suffix, where in (
        ("one_active", "state = 'ACTIVE'"),
        ("one_draft", "state = 'DRAFT'"),
        ("one_candidate", "state IN ('STAGING', 'PENDING_APPROVAL', 'APPROVED')"),
    ):
        op.create_index(
            f"uq_{table}_{suffix}", table, [parent], unique=True, postgresql_where=sa.text(where)
        )


def _definition_pair(expression: str) -> None:
    """Replace the definition/hash pair check whatever its generated name is."""
    bind = op.get_bind()
    names = [
        r[0]
        for r in bind.execute(
            sa.text(
                "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass('survey_versions') "
                "AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%definition_hash IS NULL%'"
            )
        )
    ]
    for name in names:
        op.execute(f'ALTER TABLE survey_versions DROP CONSTRAINT "{name}"')
    name = names[0] if names else "ck_survey_versions_definition_pair"
    op.execute(f'ALTER TABLE survey_versions ADD CONSTRAINT "{name}" CHECK ({expression})')


def upgrade() -> None:
    _artefact("question_modules", "module_code")
    _artefact("conversation_profiles", "profile_code")
    _versions("question_module_versions", "module_id", "question_modules", with_kind=True)
    _versions(
        "conversation_profile_versions", "profile_id", "conversation_profiles", with_kind=False
    )
    for table, (_parent, _parent_table, cols) in NEW.items():
        op.execute(_guard(table, cols, f"({BASE_TRANSITIONS})"))
        op.execute(f"""
            CREATE TRIGGER {table}_guard BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION {table}_guard();
        """)
        op.execute(f"""
            CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION {table}_guard();
        """)

    # Surveys: display name of the artefact, backfilled from its latest version.
    op.add_column("surveys", sa.Column("title", sa.String(120), nullable=True))
    op.execute("""
        UPDATE surveys s SET title = COALESCE(
            (SELECT v.title FROM survey_versions v WHERE v.survey_id = s.id
             ORDER BY v.version_no DESC LIMIT 1), s.survey_code)
    """)
    op.alter_column("surveys", "title", nullable=False)

    op.add_column(
        "survey_versions", sa.Column("definition_schema_version", sa.SmallInteger(), nullable=True)
    )
    op.add_column(
        "survey_versions", sa.Column("conversation_profile_version_id", sa.Uuid(), nullable=True)
    )
    op.add_column(
        "survey_versions",
        sa.Column("input_contract", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "survey_versions",
        sa.Column("test_only", sa.Boolean(), server_default=sa.true(), nullable=False),
    )
    op.add_column(
        "survey_versions", sa.Column("reference_program_version_id", sa.Uuid(), nullable=True)
    )
    op.create_foreign_key(
        "fk_survey_versions_profile_version",
        "survey_versions",
        "conversation_profile_versions",
        ["conversation_profile_version_id"],
        ["id"],
    )
    op.create_foreign_key(
        "fk_survey_versions_reference_program",
        "survey_versions",
        "program_versions",
        ["reference_program_version_id"],
        ["id"],
    )
    op.execute(
        "ALTER TABLE survey_versions ADD CONSTRAINT ck_survey_versions_test_only CHECK (test_only)"
    )
    # A draft holds an authoring document with no fingerprint yet, and so does a draft that was
    # discarded (DRAFT -> ARCHIVED); every frozen version has both or neither.
    _definition_pair(
        "state IN ('DRAFT', 'ARCHIVED') "
        "OR (definition_document IS NULL) = (definition_hash IS NULL)"
    )
    op.execute(_guard("survey_versions", SURVEY_0011, f"({BASE_TRANSITIONS}{SURVEY_ONLY})"))

    op.create_table(
        "survey_module_refs",
        sa.Column("survey_version_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("alias", sa.String(64), nullable=False),
        sa.Column("module_version_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(
            ["survey_version_id"],
            ["survey_versions.id"],
            name="fk_survey_module_refs_survey_version",
        ),
        sa.ForeignKeyConstraint(
            ["module_version_id"],
            ["question_module_versions.id"],
            name="fk_survey_module_refs_module_version",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("survey_version_id", "position", name="pk_survey_module_refs"),
        sa.UniqueConstraint(
            "survey_version_id", "alias", name="uq_survey_module_refs_survey_version_id_alias"
        ),
    )
    op.create_index(
        "ix_survey_module_refs_module_version_id", "survey_module_refs", ["module_version_id"]
    )
    op.execute("""
        CREATE FUNCTION survey_module_refs_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE v_state text;
        BEGIN
            IF TG_OP = 'TRUNCATE' THEN
                RAISE EXCEPTION 'CONFIG_VERSION_IMMUTABLE: survey pins are never truncated'
                    USING ERRCODE = 'P0001';
            END IF;
            SELECT state INTO v_state FROM survey_versions
            WHERE id = COALESCE(NEW.survey_version_id, OLD.survey_version_id);
            IF v_state IS DISTINCT FROM 'DRAFT' THEN
                RAISE EXCEPTION 'CONFIG_VERSION_IMMUTABLE: pins of a non-draft survey version'
                    USING ERRCODE = 'P0001';
            END IF;
            RETURN COALESCE(NEW, OLD);
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER survey_module_refs_guard
        BEFORE INSERT OR UPDATE OR DELETE ON survey_module_refs
        FOR EACH ROW EXECUTE FUNCTION survey_module_refs_guard();
    """)
    op.execute("""
        CREATE TRIGGER survey_module_refs_no_truncate BEFORE TRUNCATE ON survey_module_refs
        FOR EACH STATEMENT EXECUTE FUNCTION survey_module_refs_guard();
    """)
    op.execute(_version_state(with_new=True))


def downgrade() -> None:
    # Downgrade is only permitted on the validated test database (env.py guard).
    op.execute(_version_state(with_new=False))
    op.execute("DROP TRIGGER IF EXISTS survey_module_refs_no_truncate ON survey_module_refs")
    op.execute("DROP TRIGGER IF EXISTS survey_module_refs_guard ON survey_module_refs")
    op.execute("DROP FUNCTION IF EXISTS survey_module_refs_guard()")
    op.drop_index("ix_survey_module_refs_module_version_id", table_name="survey_module_refs")
    op.drop_table("survey_module_refs")
    op.execute(_guard("survey_versions", SURVEY_0010, f"({BASE_TRANSITIONS}{SURVEY_ONLY})"))
    _definition_pair("(definition_document IS NULL) = (definition_hash IS NULL)")
    op.execute("ALTER TABLE survey_versions DROP CONSTRAINT ck_survey_versions_test_only")
    op.drop_constraint(
        "fk_survey_versions_reference_program",
        "survey_versions",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_survey_versions_profile_version",
        "survey_versions",
        type_="foreignkey",
    )
    for col in (
        "reference_program_version_id",
        "test_only",
        "input_contract",
        "conversation_profile_version_id",
        "definition_schema_version",
    ):
        op.drop_column("survey_versions", col)
    op.drop_column("surveys", "title")
    for table in NEW:
        op.execute(f"DROP TRIGGER IF EXISTS {table}_no_truncate ON {table}")
        op.execute(f"DROP TRIGGER IF EXISTS {table}_guard ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {table}_guard()")
        for suffix in ("one_candidate", "one_draft", "one_active"):
            op.drop_index(f"uq_{table}_{suffix}", table_name=table)
    op.drop_table("conversation_profile_versions")
    op.drop_table("question_module_versions")
    op.drop_table("conversation_profiles")
    op.drop_table("question_modules")

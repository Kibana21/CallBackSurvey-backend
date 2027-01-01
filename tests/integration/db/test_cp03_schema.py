"""Covers AC-F004-036 (program versions and rule sets; REJECTED state; new guarded columns),
AC-F004-040 (evidence immutable) and the data-model constraints of migration 0010: one draft and
one candidate per artefact, `test_only` check, authorship only while DRAFT, append-only history.
Direct SQL on schema callbacksurvey_test only."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from tests.support import cp03
from tests.support.cp02 import staff
from tests.support.cp03 import CHK, PV

pytestmark = pytest.mark.db


@pytest.fixture
async def world(api: httpx.AsyncClient, database: Database) -> dict[str, Any]:
    return await cp03.world(api, database)


async def refused(database: Database, sql: str, marker: str, **params: Any) -> None:
    async with database.session() as s:
        with pytest.raises(Exception, match=marker):
            await s.execute(text(sql), params)


async def test_frozen_versions_and_governance_rows_are_immutable(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    pending = await cp03.submit(api, await cp03.draft_from_live(api, "SERVICE_FOLLOW_UP"))
    vid, rid = pending["version_id"], pending["bundled_rule_set"]["version_id"]
    immutable, transition = "CONFIG_VERSION_IMMUTABLE", "CONFIG_VERSION_TRANSITION"
    frozen_updates = (
        "program_document = '{}'::jsonb",
        "input_schema = '{}'::jsonb",
        "manual_intake_allowed = NOT manual_intake_allowed",
        "change_note = 'edited'",
        "content_hash = 'x'",
        "frozen_at = now()",
        "created_by = 'someone'",
        "hash_version = 9",
    )
    for assignment in frozen_updates:
        # Fixed test literals only, never input.
        sql = "UPDATE program_versions SET " + assignment + " WHERE id = :i"  # noqa: S608
        await refused(database, sql, immutable, i=vid)
    await refused(
        database,
        "UPDATE assignment_rule_versions SET rule_document = '{}' WHERE id = :i",
        immutable,
        i=rid,
    )
    await refused(database, "DELETE FROM program_versions WHERE id = :i", immutable, i=vid)
    await refused(database, "TRUNCATE program_versions CASCADE", immutable)
    # A frozen version never returns to DRAFT, and cannot skip approval.
    for state in ("DRAFT", "ACTIVE", "STAGING", "SUPERSEDED", "WITHDRAWN"):
        await refused(
            database,
            "UPDATE program_versions SET state = :s WHERE id = :i",
            transition,
            s=state,
            i=vid,
        )
    rejected = await api.post(
        f"{PV}/{vid}/reject",
        headers=staff(CHK),
        json={"expected_row_version": pending["row_version"], "comment": "Returned"},
    )
    assert rejected.json()["state"] == "REJECTED"
    for state in ("DRAFT", "PENDING_APPROVAL", "APPROVED", "ARCHIVED"):
        await refused(
            database,
            "UPDATE program_versions SET state = :s WHERE id = :i",
            transition,
            s=state,
            i=vid,
        )
        await refused(
            database,
            "UPDATE assignment_rule_versions SET state = :s WHERE id = :i",
            transition,
            s=state,
            i=rid,
        )
    # WITHDRAWN exists for survey versions only (L11).
    await refused(
        database,
        "UPDATE program_versions SET state = 'WITHDRAWN' WHERE state = 'ACTIVE'",
        transition,
    )

    await refused(
        database,
        "UPDATE configuration_reviews SET evidence = '{}'::jsonb",
        "CONFIG_REVIEW_IMMUTABLE",
    )
    await refused(
        database,
        "UPDATE configuration_reviews SET decision_comment = 'again'",
        "CONFIG_REVIEW_IMMUTABLE",
    )
    await refused(database, "DELETE FROM configuration_reviews", "CONFIG_APPEND_ONLY")
    await refused(
        database, "UPDATE configuration_lifecycle_events SET comment = 'x'", "CONFIG_APPEND_ONLY"
    )
    await refused(database, "DELETE FROM configuration_lifecycle_events", "CONFIG_APPEND_ONLY")
    await refused(
        database,
        "TRUNCATE configuration_lifecycle_events",
        "CONFIG_APPEND_ONLY|pending trigger events",  # the deferred reference check is queued
    )
    await refused(database, "DELETE FROM configuration_version_authors", "CONFIG_APPEND_ONLY")
    # Authorship is recorded only while the version is a draft.
    await refused(
        database,
        "INSERT INTO configuration_version_authors "
        "VALUES ('PROGRAM', :i, 'principal:x', now(), now())",
        "CONFIG_AUTHORS_IMMUTABLE",
        i=vid,
    )
    await refused(
        database,
        "UPDATE configuration_version_authors SET actor_ref = 'principal:y' WHERE version_id = :i",
        "CONFIG_AUTHORS_IMMUTABLE",
        i=vid,
    )


async def test_constraints_of_migration_0010(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    draft = await cp03.draft_from_live(api, "SERVICE_FOLLOW_UP")
    copy_row = (
        "INSERT INTO program_versions (id, program_id, version_no, state, test_only, "
        "manual_intake_allowed, input_schema, classification_map, input_schema_hash, content_hash) "
        "SELECT gen_random_uuid(), program_id, 90 + :n, :s, :t, manual_intake_allowed, "
        "input_schema, classification_map, input_schema_hash, content_hash "
        "FROM program_versions WHERE id = :i"
    )
    vid = draft["version_id"]
    await refused(
        database, copy_row, "uq_program_versions_one_draft", n=1, s="DRAFT", t=True, i=vid
    )
    await refused(database, copy_row, "test_only", n=2, s="ARCHIVED", t=False, i=vid)
    await refused(
        database, "UPDATE program_versions SET test_only = false WHERE id = :i", "test_only", i=vid
    )
    await refused(
        database, copy_row, "ck_program_versions_state|state", n=3, s="LIVE", t=True, i=vid
    )
    async with database.unit_of_work() as s:
        await s.execute(text(copy_row), {"n": 4, "s": "APPROVED", "t": True, "i": vid})
    await refused(
        database,
        copy_row,
        "uq_program_versions_one_candidate",
        n=5,
        s="PENDING_APPROVAL",
        t=True,
        i=vid,
    )
    # Reviews and lifecycle events must reference an existing version (deferred check).
    orphan = (
        "INSERT INTO configuration_lifecycle_events (id, organisation_id, artefact_type, "
        "artefact_id, version_id, version_no, to_state, command, actor_type, actor_ref, "
        "occurred_at, correlation_id) SELECT gen_random_uuid(), organisation_id, 'PROGRAM', "
        "gen_random_uuid(), gen_random_uuid(), 1, 'DRAFT', 'CREATE', 'SYSTEM', 'x', now(), 'c' "
        "FROM programs LIMIT 1"
    )
    async with database.session() as s:
        await s.execute(text(orphan))
        with pytest.raises(Exception, match="CONFIG_VERSION_MISSING"):
            await s.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    # The seeded CP-02 rows were not rewritten: defaults only.
    async with database.session() as s:
        row = (
            await s.execute(
                text(
                    "SELECT hash_version, row_version, created_by, program_document::text "
                    "FROM program_versions WHERE version_no = 1 ORDER BY created_at LIMIT 1"
                )
            )
        ).one()
    assert tuple(row) == (1, 0, "system:seed", '{"derived_facts": []}')


async def test_module_style_and_survey_versions_are_guarded_by_the_database(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F004-036 for the tables of migration 0011: frozen content, deletes, truncation,
    forbidden transitions, the pins of a frozen survey, and `test_only`."""
    from tests.support import m2

    await m2.load_fixtures(api, database)
    immutable, transition = "CONFIG_VERSION_IMMUTABLE", "CONFIG_VERSION_TRANSITION"
    live: dict[str, str] = {}
    for kind, code in (
        ("module", "GEN_OPENING"),
        ("profile", "STANDARD_CALLBACK"),
        ("survey", "PSV_GENERAL"),
    ):
        live[kind] = (await m2.by_code(api, kind, code))["active_version"]["version_id"]
    tables = {
        "module": (
            "question_module_versions",
            (
                "definition_document = '{}'::jsonb",
                "kind = 'STANDARD'",
                "input_contract = '[{\"x\": 1}]'::jsonb",
                "title = 'x'",
            ),
        ),
        "profile": (
            "conversation_profile_versions",
            ("definition_document = '{}'::jsonb", "title = 'x'"),
        ),
        "survey": (
            "survey_versions",
            (
                "definition_document = '{}'::jsonb",
                "input_contract = '[{\"x\": 1}]'::jsonb",
                "definition_schema_version = 3",
                "title = 'x'",
                "conversation_profile_version_id = NULL",
            ),
        ),
    }
    for kind, (table, assignments) in tables.items():
        for assignment in assignments:
            # Fixed test literals only, never input.
            sql = f"UPDATE {table} SET {assignment} WHERE id = :i"  # noqa: S608
            await refused(database, sql, immutable, i=live[kind])
        await refused(database, f"DELETE FROM {table} WHERE id = :i", immutable, i=live[kind])  # noqa: S608
        await refused(database, f"TRUNCATE {table} CASCADE", immutable)
        for state in ("DRAFT", "PENDING_APPROVAL", "APPROVED", "REJECTED"):
            sql = f"UPDATE {table} SET state = '{state}' WHERE id = :i"  # noqa: S608
            await refused(database, sql, transition, i=live[kind])
        await refused(
            database,
            f"UPDATE {table} SET test_only = false WHERE id = :i",  # noqa: S608
            "test_only|CONFIG_VERSION_IMMUTABLE",
            i=live[kind],
        )
    # Only a survey can be withdrawn; nothing leaves the withdrawn state.
    await refused(
        database,
        "UPDATE question_module_versions SET state = 'WITHDRAWN' WHERE id = :i",
        transition,
        i=live["module"],
    )
    # The pins of a frozen survey version cannot be changed, removed or added to.
    for sql in (
        "UPDATE survey_module_refs SET alias = 'other' WHERE survey_version_id = :i",
        "DELETE FROM survey_module_refs WHERE survey_version_id = :i",
        "INSERT INTO survey_module_refs (survey_version_id, position, alias) VALUES (:i, 99, 'x')",
    ):
        await refused(database, sql, immutable, i=live["survey"])
    await refused(database, "TRUNCATE survey_module_refs", immutable)
    # A returned version is frozen too.
    draft = await m2.new_draft(api, "module", "GEN_OPENING")
    pending = await cp03.submit(api, draft, base=m2.MV)
    r = await api.post(
        f"{m2.MV}/{pending['version_id']}/reject",
        headers=staff(CHK),
        json={"expected_row_version": pending["row_version"], "comment": "Synthetic return"},
    )
    assert r.json()["state"] == "REJECTED"
    await refused(
        database,
        "UPDATE question_module_versions SET state = 'DRAFT' WHERE id = :i",
        transition,
        i=pending["version_id"],
    )
    await refused(
        database,
        "UPDATE question_module_versions SET definition_document = '{}' WHERE id = :i",
        immutable,
        i=pending["version_id"],
    )
    # One draft and one candidate per artefact, by unique index.
    async with database.session() as s:
        names = {
            r[0]
            for r in await s.execute(
                text(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
                    "AND indexname LIKE 'uq_%_one_%'"
                )
            )
        }
    for table in ("question_module_versions", "conversation_profile_versions", "survey_versions"):
        assert {f"uq_{table}_one_{k}" for k in ("active", "draft", "candidate")} <= names

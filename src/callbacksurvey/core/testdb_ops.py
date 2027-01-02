"""Destructive test-schema operations, confined to the validated `callbacksurvey_test` schema.

Every function re-verifies the live destination first (ADR-016; owner clarification).
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from callbacksurvey.core.dbtarget import (
    DatabaseTarget,
    assert_connected_to_target_async,
    require_test_target,
)

# Deletion order respects foreign keys. Catalogue tables (migration seed) are never touched.
CLEANUP_TABLES = (
    # CP-04 Milestone 1 (runs reference cases, versions and each other)
    "response_revisions",
    "survey_run_events",
    "survey_runs",
    "conversation_workflow_snapshots",
    # CP-03 Milestone 3 (reference cases, assignments and survey versions)
    "assignment_decisions",
    "configuration_version_holds",
    # CP-02 (children first)
    "outbox_events",
    "case_events",
    "case_assignments",
    "case_context_snapshots",
    "call_attempts",
    "callback_cases",
    "callback_requests",
    # CP-03 governance (no foreign keys to the version tables)
    "configuration_lifecycle_events",
    "configuration_reviews",
    "configuration_version_authors",
    # CP-03 Milestone 2 (pins first; module and style versions after the surveys that pin them)
    "survey_module_refs",
    "assignment_rule_versions",
    "survey_versions",
    "surveys",
    "question_module_versions",
    "question_modules",
    "conversation_profile_versions",
    "conversation_profiles",
    "program_versions",
    "programs",
    "source_program_grants",
    "source_systems",
    # CP-01
    "bff_sessions",
    "role_assignments",
    "principals",
    "audit_checkpoints",
    "audit_events",
    "audit_chain_heads",
    "organisations",
)
AUDIT_TRIGGER_TABLES = frozenset(
    {
        "response_revisions",
        "survey_run_events",
        "conversation_workflow_snapshots",
        "audit_events",
        "assignment_decisions",
        "configuration_version_holds",
        # CP-02 append-only / immutable-version tables (same guarded handling as audit)
        "case_events",
        "case_assignments",
        "case_context_snapshots",
        "program_versions",
        "survey_versions",
        "assignment_rule_versions",
        "configuration_lifecycle_events",
        "configuration_reviews",
        "configuration_version_authors",
        "survey_module_refs",
        "question_module_versions",
        "conversation_profile_versions",
    }
)


async def existing_tables(conn: AsyncConnection) -> set[str]:
    rows = await conn.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
    )
    return {r[0] for r in rows}


async def controlled_cleanup(conn: AsyncConnection, target: DatabaseTarget) -> None:
    """Delete CP-01 runtime rows in the validated test schema (committed-data tests, e2e)."""
    require_test_target(target)
    if conn.in_transaction():
        await conn.rollback()
    async with conn.begin():
        # Identity is verified inside the same transaction that performs the deletions.
        await assert_connected_to_target_async(conn, target)
        present = await existing_tables(conn)
        for table in CLEANUP_TABLES:
            if table not in present:
                continue
            if table in AUDIT_TRIGGER_TABLES:
                await conn.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))
            await conn.execute(text(f"DELETE FROM {table}"))  # noqa: S608 - fixed allowlist
            if table in AUDIT_TRIGGER_TABLES:
                await conn.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER USER"))

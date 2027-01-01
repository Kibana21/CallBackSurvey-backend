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
    # CP-02 (children first)
    "outbox_events",
    "case_events",
    "case_assignments",
    "case_context_snapshots",
    "call_attempts",
    "callback_cases",
    "callback_requests",
    "assignment_rule_versions",
    "survey_versions",
    "surveys",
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
        "audit_events",
        # CP-02 append-only / immutable-version tables (same guarded handling as audit)
        "case_events",
        "case_assignments",
        "case_context_snapshots",
        "program_versions",
        "survey_versions",
        "assignment_rule_versions",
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

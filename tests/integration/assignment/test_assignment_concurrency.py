"""Covers AC-F005-021..-023 under concurrency (owner instruction, Milestone 4): two or more
supervisors assigning or reassigning the same case at the same instant, on separate database
connections with committed data. The case row lock, the version check and the unique index on
replaced assignments together allow exactly one of them; the others change nothing."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacksurvey.core.clock import FakeClock
from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.core.dbtarget import DatabaseTarget
from callbacksurvey.main import create_app
from callbacksurvey.modules.access.synthetic_seed import seed_synthetic
from callbacksurvey.modules.configuration.synthetic_seed import seed_cp02
from callbacksurvey.modules.organisation.bootstrap import bootstrap_organisation
from tests.support import m3, tokens
from tests.support.m3 import SFU

pytestmark = pytest.mark.db


@pytest.fixture
async def committed_api(
    db_engine: AsyncEngine,
    db_target: DatabaseTarget,
    api_settings: Settings,
    committed_cleanup: None,
) -> AsyncIterator[tuple[httpx.AsyncClient, Database]]:
    """App bound to the engine (one connection per request) with committed fixtures."""
    database = Database(db_engine, db_target)
    org = await bootstrap_organisation(database, api_settings, "Synthetic organisation")
    await seed_cp02(database, api_settings, org)
    await seed_synthetic(database, api_settings)
    app = create_app(
        api_settings, database=database, token_validator=tokens.validator(), clock=FakeClock()
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://api"
    ) as client:
        client.app = app  # type: ignore[attr-defined]
        await m3.world(client, database)
        yield client, database


async def _rows(database: Database, case_id: str) -> tuple[int, int, int, int]:
    """(assignments, assignments nothing replaces, assigned decisions, assignment audit rows)."""
    async with database.session() as s:
        total = await s.scalar(
            text("SELECT count(*) FROM case_assignments WHERE case_id = :c"), {"c": case_id}
        )
        current = await s.scalar(
            text(
                "SELECT count(*) FROM case_assignments a WHERE a.case_id = :c AND NOT EXISTS "
                "(SELECT 1 FROM case_assignments b WHERE b.supersedes_id = a.id)"
            ),
            {"c": case_id},
        )
        decided = await s.scalar(
            text(
                "SELECT count(*) FROM assignment_decisions "
                "WHERE case_id = :c AND outcome = 'ASSIGNED'"
            ),
            {"c": case_id},
        )
        audited = await s.scalar(
            text(
                "SELECT count(*) FROM audit_events WHERE action IN "
                "('case.assigned', 'case.reassigned') AND details->>'case_id' = :c"
            ),
            {"c": case_id},
        )
    return int(total or 0), int(current or 0), int(decided or 0), int(audited or 0)


async def test_simultaneous_assignments_leave_exactly_one_current_assignment(
    committed_api: tuple[httpx.AsyncClient, Database],
) -> None:
    api, database = committed_api
    r = await m3.intake(api, SFU, m3.customer(SFU, "no-match"), "RACE-ASSIGN-1")
    assert r.status_code == 201, r.text
    case_id = r.json()["case_id"]
    waiting = await m3.case(api, case_id)
    assert waiting["status"] == "PENDING_ASSIGNMENT"

    # Eight supervisors' requests at once, half for each survey, all with the version they saw.
    codes = ["SFU_STANDARD", "SFU_PRIORITY"] * 4
    results = await asyncio.gather(
        *[
            m3.assign(
                api, case_id, "SELECT_SURVEY", survey_code=c, row_version=waiting["row_version"]
            )
            for c in codes
        ]
    )
    statuses = Counter(r.status_code for r in results)
    assert statuses == {200: 1, 409: 7}, statuses
    assert {r.json()["code"] for r in results if r.status_code == 409} <= {
        "VERSION_CONFLICT",
        "INVALID_STATE_TRANSITION",
    }
    winner = next(r for r in results if r.status_code == 200).json()
    assert await _rows(database, case_id) == (1, 1, 1, 1)
    ready = await m3.case(api, case_id)
    assert ready["status"] == "READY"
    assert ready["assignment"]["survey_code"] == winner["case"]["assignment"]["survey_code"]
    assert ready["row_version"] == waiting["row_version"] + 1

    # The same race for a reassignment before any call attempt: one replacement, never two.
    other = (
        "SFU_PRIORITY" if ready["assignment"]["survey_code"] == "SFU_STANDARD" else ("SFU_STANDARD")
    )
    results = await asyncio.gather(
        *[
            m3.assign(
                api,
                case_id,
                "SELECT_SURVEY",
                "INCORRECT_ASSIGNMENT",
                other,
                row_version=ready["row_version"],
            )
            for _ in range(6)
        ]
    )
    assert Counter(r.status_code for r in results) == {200: 1, 409: 5}
    assert await _rows(database, case_id) == (2, 1, 2, 2)
    final = await m3.case(api, case_id)
    assert (final["status"], final["assignment"]["survey_code"]) == ("READY", other)
    async with database.session() as s:
        replaced = await s.scalar(
            text(
                "SELECT count(*) FROM (SELECT supersedes_id FROM case_assignments "
                "WHERE supersedes_id IS NOT NULL GROUP BY supersedes_id HAVING count(*) > 1) x"
            )
        )
        events = await s.scalar(
            text(
                "SELECT count(*) FROM case_events "
                "WHERE case_id = :c AND event_type = 'CASE_ASSIGNED'"
            ),
            {"c": case_id},
        )
    assert int(replaced or 0) == 0
    assert int(events or 0) == 2

    # A re-check and a manual choice at the same instant: still one outcome.
    r = await m3.intake(api, SFU, m3.customer(SFU, "no-match"), "RACE-ASSIGN-2")
    second = r.json()["case_id"]
    seen = (await m3.case(api, second))["row_version"]
    mixed = await asyncio.gather(
        m3.assign(api, second, "REEVALUATE", "RULES_PUBLISHED", row_version=seen),
        m3.assign(api, second, "SELECT_SURVEY", survey_code="SFU_STANDARD", row_version=seen),
        m3.assign(api, second, "REEVALUATE", "RULES_PUBLISHED", row_version=seen),
    )
    # A re-check that still selects nothing leaves the case as it was (its version does not
    # move), so it may succeed beside another command; what may never happen is two assignments.
    assert {r.status_code for r in mixed} <= {200, 409}
    assigned = [r for r in mixed if r.status_code == 200 and r.json()["case"]["status"] == "READY"]
    assert len(assigned) <= 1
    total, current, decided, audited = await _rows(database, second)
    assert (total, current, decided, audited) == (len(assigned),) * 4
    after = await m3.case(api, second)
    assert (after["status"] == "READY") == (total == 1)
    async with database.session() as s:
        recorded = await s.scalar(
            text("SELECT count(*) FROM assignment_decisions WHERE case_id = :c"), {"c": second}
        )
    # One decision from intake and one for every command that was accepted; none for a refusal.
    assert int(recorded or 0) == 1 + sum(1 for r in mixed if r.status_code == 200)

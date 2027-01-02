"""Covers AC-F006-008 (atomic start gate), 036 and 061 (f, h): TC-F006-008, 036, 061. Separate
database connections with committed data: two answers to the same turn at the same instant; a
hold placed at the same moment as a start, in both orders; a transaction rolled back in the
middle of a call and retried."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from callbacksurvey.core.clock import FakeClock
from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.core.dbtarget import DatabaseTarget
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.main import create_app
from callbacksurvey.modules.access.synthetic_seed import seed_synthetic
from callbacksurvey.modules.configuration.models import ConfigurationVersionHold
from callbacksurvey.modules.configuration.synthetic_seed import seed_cp02
from callbacksurvey.modules.conversation import service
from callbacksurvey.modules.organisation.bootstrap import bootstrap_organisation
from tests.support import m2, m3, tokens
from tests.support.cp02 import staff
from tests.support.cp04 import CU_A, CU_C, ServiceConv
from tests.unit.conversation.test_engine_golden import SFU_C

pytestmark = pytest.mark.db


@pytest.fixture
async def committed(
    db_engine: AsyncEngine,
    db_target: DatabaseTarget,
    api_settings: Settings,
    committed_cleanup: None,
) -> AsyncIterator[tuple[httpx.AsyncClient, Database, FakeClock]]:
    """App bound to the engine (one connection per request) with committed fixtures."""
    database = Database(db_engine, db_target)
    clock = FakeClock()
    org = await bootstrap_organisation(database, api_settings, "Synthetic organisation")
    await seed_cp02(database, api_settings, org)
    await seed_synthetic(database, api_settings)
    app = create_app(
        api_settings, database=database, token_validator=tokens.validator(), clock=clock
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://api"
    ) as client:
        client.app = app  # type: ignore[attr-defined]
        await m3.world(client, database)
        yield client, database, clock


REVISIONS = (
    "SELECT count(*) FROM response_revisions "
    "WHERE run_id = :r AND question_key = 'service.issue_resolved'"
)


async def scalar(database: Database, sql: str, **params: Any) -> Any:
    async with database.session() as s:
        return await s.scalar(text(sql), params)


async def test_two_answers_to_the_same_turn_at_the_same_instant(
    committed: tuple[httpx.AsyncClient, Database, FakeClock],
) -> None:
    api, database, clock = committed
    conv = ServiceConv(database, api.app.state.settings, clock)  # type: ignore[attr-defined]
    await conv.start("SFU_STANDARD", CU_C)
    await conv.run({k: SFU_C[k] for k in list(SFU_C)[:2]})
    pairs = {"service.issue_resolved": (True, False), "service.satisfaction_score": (3, 8)}
    for question, (one, two) in pairs.items():
        assert conv.key == question
        alias = conv.last["directive"]["state_id"]
        first = conv.build("submit_answer", state_id=alias, status="ANSWERED", value=one)
        second = conv.build("submit_answer", state_id=alias, status="ANSWERED", value=two)

        async def send(call: dict[str, Any]) -> dict[str, Any]:
            async with database.unit_of_work() as s:
                out: dict[str, Any] = await service.dispatch(await conv.ctx(s), conv.run_id, call)
                return out

        results = await asyncio.gather(send(first), send(second))
        assert sorted(r["result"] for r in results) == ["ACCEPTED", "REJECTED"]
        loser = next(r for r in results if r["result"] == "REJECTED")
        winner = next(r for r in results if r["result"] == "ACCEPTED")
        assert loser["error_code"] == "STALE_STATE"
        assert loser["directive"]["state_id"] == winner["directive"]["state_id"]  # where it is now
        conv.last = winner
        count = await scalar(
            database,
            "SELECT count(*) FROM response_revisions WHERE run_id = :r AND question_key = :q",
            r=conv.run_id,
            q=question,
        )
        assert count == 1
    sequence = await scalar(
        database,
        "SELECT array_agg(seq ORDER BY seq) FROM survey_run_events WHERE run_id = :r",
        r=conv.run_id,
    )
    assert sequence == list(range(1, len(sequence) + 1))  # gapless
    row = await conv.row()
    assert row.event_seq == len(sequence)


async def test_a_call_rolled_back_in_the_middle_leaves_nothing_and_is_retried_once(
    committed: tuple[httpx.AsyncClient, Database, FakeClock],
) -> None:
    api, database, clock = committed
    conv = ServiceConv(database, api.app.state.settings, clock)  # type: ignore[attr-defined]
    await conv.start("SFU_STANDARD", CU_C)
    await conv.run({k: SFU_C[k] for k in list(SFU_C)[:2]})
    before = (await conv.row()).state_document
    events = await scalar(
        database, "SELECT count(*) FROM survey_run_events WHERE run_id = :r", r=conv.run_id
    )
    call = conv.build(
        "submit_answer", state_id=conv.last["directive"]["state_id"], status="ANSWERED", value=True
    )

    class BoomError(RuntimeError):
        pass

    async def fail_before_commit() -> None:
        async with database.unit_of_work() as s:
            out = await service.dispatch(await conv.ctx(s), conv.run_id, call)
            assert out["result"] == "ACCEPTED"  # written in the transaction, not yet committed
            raise BoomError  # the failure arrives after the writes and before the commit

    with pytest.raises(BoomError):
        await fail_before_commit()
    assert (await conv.row()).state_document == before
    assert (
        await scalar(
            database, "SELECT count(*) FROM survey_run_events WHERE run_id = :r", r=conv.run_id
        )
        == events
    )
    assert (
        await scalar(
            database,
            REVISIONS,
            r=conv.run_id,
        )
        == 0
    )
    retried = await conv.send(call)  # the same call id: nothing of the first try remains
    assert (retried["result"], retried["outcome"]) == ("ACCEPTED", "ANSWER_RECORDED")
    again = await conv.send(call)
    assert again["result"] == "REPLAYED"
    assert (
        await scalar(
            database,
            REVISIONS,
            r=conv.run_id,
        )
        == 1
    )


async def _case(api: httpx.AsyncClient, ref: str) -> tuple[uuid.UUID, uuid.UUID]:
    r = await m3.intake(api, m3.PSV, CU_A, ref)
    assert r.status_code == 201, r.text
    survey = await m2.by_code(api, "survey", "PSV_ILP_NFTF")
    return uuid.UUID(r.json()["case_id"]), uuid.UUID(survey["active_version"]["version_id"])


async def test_a_hold_and_a_start_at_the_same_moment_are_serialised_in_both_orders(
    committed: tuple[httpx.AsyncClient, Database, FakeClock],
) -> None:
    """The start gate reads the version under a row lock, in the transaction that creates the
    run. Whichever of the two commits first decides; there is never a run started on a version
    that was already on hold."""
    api, database, clock = committed
    conv = ServiceConv(database, api.app.state.settings, clock)  # type: ignore[attr-defined]
    case_id, version_id = await _case(api, "CP04-RACE-1")

    async def start() -> Any:
        async with database.unit_of_work() as s:
            return await service.start_case_run(await conv.ctx(s), case_id)

    # --- 1. the hold is first, still uncommitted: the start waits, then is refused --------------
    org_id = await scalar(
        database, "SELECT organisation_id FROM callback_cases WHERE id = :c", c=case_id
    )
    holder = database.session()
    await holder.begin()
    await holder.execute(
        text("SELECT id FROM survey_versions WHERE id = :v FOR UPDATE"), {"v": version_id}
    )
    waiting = asyncio.create_task(start())
    await asyncio.sleep(0.4)
    assert not waiting.done()  # it is waiting for the version row, not running past the hold
    holder.add(
        ConfigurationVersionHold(
            id=uuid.uuid4(),
            organisation_id=org_id,
            survey_version_id=version_id,
            reason_code="SYNTHETIC_TEST",
            comment="Synthetic hold for a concurrency test",
            placed_by="tester:cp04",
            placed_at=clock.now(),
            correlation_id="cp04-race",
        )
    )
    await holder.commit()
    await holder.close()
    with pytest.raises(ProblemError) as refused:
        await waiting
    assert refused.value.code == "SURVEY_VERSION_UNAVAILABLE"
    assert (
        await scalar(database, "SELECT count(*) FROM survey_runs WHERE case_id = :c", c=case_id)
        == 0
    )
    r = await api.post(
        f"{m2.SV}/{version_id}/hold/release",
        headers=staff(m3.CHK),
        json={"comment": "Synthetic release"},
    )
    assert r.status_code == 200, r.text
    # --- 2. the start is first, still uncommitted: the hold waits, then is placed ---------------
    starter = database.session()
    await starter.begin()
    loaded = await service.start_case_run(await conv.ctx(starter), case_id)
    hold = asyncio.create_task(
        api.post(
            f"{m2.SV}/{version_id}/hold",
            headers=staff(m3.CHK),
            json={"reason_code": "DEFECT_FOUND", "comment": "Synthetic hold for a test"},
        )
    )
    await asyncio.sleep(0.4)
    assert not hold.done()
    await starter.commit()
    await starter.close()
    placed = await hold
    assert placed.status_code == 200, placed.text
    run = await scalar(database, "SELECT status FROM survey_runs WHERE id = :r", r=loaded.run.id)
    assert (
        run == "IN_PROGRESS"
    )  # it started before the hold existed; CP-04 flags it on its next turn
    # --- 3. many at once: exactly one outcome each time, and no error other than the refusal ----
    outcomes = []
    for i in range(6):
        await api.post(
            f"{m2.SV}/{version_id}/hold/release",
            headers=staff(m3.CHK),
            json={"comment": "Synthetic release"},
        )
        other, _ = await _case(api, f"CP04-RACE-{i + 2}")

        async def try_start(cid: uuid.UUID = other) -> str:
            try:
                async with database.unit_of_work() as s:
                    await service.start_case_run(await conv.ctx(s), cid)
                return "STARTED"
            except ProblemError as exc:
                return exc.code

        result, response = await asyncio.gather(
            try_start(),
            api.post(
                f"{m2.SV}/{version_id}/hold",
                headers=staff(m3.CHK),
                json={"reason_code": "DEFECT_FOUND", "comment": "Synthetic hold for a test"},
            ),
        )
        assert response.status_code == 200, response.text
        assert result in ("STARTED", "SURVEY_VERSION_UNAVAILABLE")
        rows = await scalar(
            database, "SELECT count(*) FROM survey_runs WHERE case_id = :c", c=other
        )
        assert rows == (1 if result == "STARTED" else 0)
        outcomes.append(result)
    assert len(outcomes) == 6

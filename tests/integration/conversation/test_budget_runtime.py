"""Covers AC-F006-030 as it behaves through a whole conversation (CP-04 Milestone 2 closure,
owner instruction of 2 Jan 2027: "Do not assume that a context fitting within its budget at
session start will necessarily fit throughout the conversation. Record and test the existing
budget behaviour").

These tests RECORD the behaviour that exists; they change none of it. What they establish:

1. The budget is decided once, when a test starts, against the structure of the survey with
   everything released. It does not include what only a running conversation adds: the answers
   accepted so far and the customer fields released after verification.
2. A context built later can therefore be larger than the figure the start was decided on, and
   the run does not check its deliveries against a budget (none is stored on the run).
3. Nothing is ever shortened to fit: a context read with a budget that is too small is refused,
   at any point of the conversation, with its size.
4. Protected instructions, privacy rules and the mandatory structure of the workflow are
   complete in every context, however long the conversation is.
5. Customer content is data and is limited to 500 characters per value in a provider-safe
   context (compiler rule V-7); a value cut this way carries no marker.
6. A corrected answer replaces the earlier value; it does not accumulate.

No model is called. Token figures are estimates (characters / 4)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from callbacksurvey.core.clock import FakeClock
from callbacksurvey.core.db import Database
from callbacksurvey.modules.conversation import context as contexts
from callbacksurvey.modules.conversation import service
from tests.integration.conversation.test_modes import outcome
from tests.support import m3
from tests.support.cp04 import CU_A, CU_C, ServiceConv
from tests.unit.conversation.test_engine_golden import PSV_A, SFU_C

pytestmark = pytest.mark.db
LONG = "The refund took three weeks and nobody called me back. " * 9  # 495 characters


async def read(conv: ServiceConv, database: Database, **kw: Any) -> dict[str, Any]:
    async with database.unit_of_work() as s:
        out: dict[str, Any] = await service.context(await conv.ctx(s), conv.run_id, **kw)
    return out


async def estimate(conv: ServiceConv, database: Database, mode: str) -> dict[str, Any]:
    async with database.unit_of_work() as s:
        loaded = await service.load(await conv.ctx(s), conv.run_id)
    size: dict[str, Any] = contexts.largest_context(loaded.engine, run_id="x" * 36, mode=mode)
    return size


@pytest.mark.parametrize("mode", ["STEP_BY_STEP", "FULL_WORKFLOW", "HYBRID"])
async def test_a_context_grows_during_a_long_conversation_and_is_never_shortened(
    api: httpx.AsyncClient, database: Database, clock: FakeClock, mode: str
) -> None:
    await m3.world(api, database)
    settings = api.app.state.settings  # type: ignore[attr-defined]
    conv = await ServiceConv(database, settings, clock).start(
        "PSV_ILP_NFTF", CU_A, delivery_mode=mode
    )
    decided = await estimate(conv, database, mode)  # what a start budget is compared with
    start = await read(conv, database, mode=mode)
    await conv.run(PSV_A)  # the largest fixture, every module, to the end
    assert conv.ended is not None
    end = await read(conv, database, mode=mode)
    delivered = (await outcome(database, conv))["delivered"]
    print(
        f"BUDGET {mode}: decided_on={decided['approx_tokens']} "
        f"start={start['size']['approx_tokens']} "
        f"end_session_start={end['size']['approx_tokens']} deliveries={len(delivered)} "
        f"largest_delivery={max(d['approx_tokens'] for d in delivered)} (estimated tokens)"
    )
    # 1 and 2: a model joining at the end needs more than the figure the start was decided on,
    # in the modes that carry the accepted answers.
    assert start["size"]["approx_tokens"] <= decided["approx_tokens"]
    if mode == "FULL_WORKFLOW":
        # The full-workflow context carries no answers: only the released customer fields.
        assert end["size"]["approx_tokens"] >= decided["approx_tokens"]
    else:
        assert end["size"]["approx_tokens"] > decided["approx_tokens"]
        assert len(end["accepted_answers"]) > 10
    # ... and no delivery of the run was checked against a budget: none is stored on the run.
    row = await conv.row()
    assert not hasattr(row, "context_budget_tokens")
    # 3: asked for with the start figure as its budget, the later context is refused, with its
    # size. It is not shortened.
    too_small = min(decided["approx_tokens"], end["size"]["approx_tokens"] - 1)
    with pytest.raises(contexts.ContextBudgetExceededError) as refused:
        await read(conv, database, mode=mode, budget_tokens=too_small)
    assert refused.value.approx_tokens == end["size"]["approx_tokens"]
    assert refused.value.budget_tokens == too_small
    same = await read(conv, database, mode=mode, budget_tokens=end["size"]["approx_tokens"])
    assert same["context_hash"] == end["context_hash"]  # with room: the identical context
    # 4: the protected instructions and the mandatory structure are complete at the end.
    assert end["agent"] == start["agent"]
    assert end["global_behaviour"] == start["global_behaviour"]
    rules = " ".join(str(r) for r in end["agent"].values())
    assert "never" in rules.lower()
    if "workflow" in end:
        states = end["workflow"]["states"]
        assert len(states) == len(start["workflow"]["states"])
        assert all("mandatory" in s for s in states if s["type"] == "question")
        assert end["workflow"]["release"] == "VERIFIED"
        assert all(s["released"] for s in states)


async def test_large_answers_corrections_and_the_verification_release(
    api: httpx.AsyncClient, database: Database, clock: FakeClock
) -> None:
    await m3.world(api, database)
    settings = api.app.state.settings  # type: ignore[attr-defined]
    conv = await ServiceConv(database, settings, clock).start(
        "SFU_STANDARD", CU_C, delivery_mode="HYBRID"
    )
    decided = await estimate(conv, database, "HYBRID")
    replies = {**SFU_C, "service.what_could_improve": LONG, "conclusion.anything_else": LONG}
    await conv.run({k: replies[k] for k in list(replies)[:5]})  # up to the first long answer
    update = await read(conv, database, mode="HYBRID", kind="UPDATE")
    answers = {a["state_id"]: a for a in update["accepted_answers"]}
    long_alias = conv.aliases["step:service.what_could_improve"]
    assert answers[long_alias]["value"] == LONG.strip()  # in full: nothing cut at 495 characters
    # A correction replaces the value: one entry per question, before and after.
    before = len(update["accepted_answers"])
    score = conv.aliases["step:service.satisfaction_score"]
    out = await conv.call(
        "submit_answer", state_id=score, status="ANSWERED", value=2, correction=True
    )
    assert out["outcome"] == "ANSWER_REVISED"
    corrected = await read(conv, database, mode="HYBRID", kind="UPDATE")
    assert len(corrected["accepted_answers"]) == before
    assert {a["state_id"]: a for a in corrected["accepted_answers"]}[score]["value"] == 2
    await conv.run(replies)
    assert conv.ended is not None
    # The one verification release is the largest update and was inside the figure decided on;
    # ordinary updates grow with the answers and stay far below it.
    delivered = (await outcome(database, conv))["delivered"]
    releases = [d for d in delivered if d["release"]]
    ordinary = [d for d in delivered if d["kind"] == "UPDATE" and not d["release"]]
    assert len(releases) == 1
    assert max(d["approx_tokens"] for d in ordinary) < releases[0]["approx_tokens"]
    assert releases[0]["approx_tokens"] < decided["approx_tokens"]
    assert ordinary[-1]["approx_tokens"] > ordinary[0]["approx_tokens"]  # it does grow
    print(
        "BUDGET updates HYBRID: "
        f"first={ordinary[0]['approx_tokens']} last={ordinary[-1]['approx_tokens']} "
        f"release={releases[0]['approx_tokens']} decided_on={decided['approx_tokens']}"
    )
    # 5: customer content is data and is limited per value (V-7). The limit is 500 characters.
    assert contexts.VALUE_LIMIT == 500
    assert len(contexts.clean("x" * 4000)) == 500
    assert contexts.clean(LONG.strip()) == LONG.strip()


async def test_failed_verification_releases_nothing_whatever_the_budget(
    api: httpx.AsyncClient, database: Database, clock: FakeClock
) -> None:
    await m3.world(api, database)
    settings = api.app.state.settings  # type: ignore[attr-defined]
    conv = await ServiceConv(database, settings, clock).start(
        "SFU_STANDARD", CU_C, delivery_mode="FULL_WORKFLOW", context_budget_tokens=1_000_000
    )
    await conv.run({"opening.good_time": True})
    for _ in range(2):
        await conv.answer("Somebody Else")
    assert conv.ended is not None
    assert conv.ended["end_reason"] == "IDENTITY_FAILED"
    delivered = (await outcome(database, conv))["delivered"]
    assert [(d["kind"], d["release"]) for d in delivered] == [("SESSION_START", False)]
    after = await read(conv, database, mode="FULL_WORKFLOW")
    assert after["workflow"]["release"] == "BEFORE_VERIFICATION"
    assert after["released_fields"] == []
    assert not any(s["released"] for s in after["workflow"]["states"] if s["stage"] == "BODY")

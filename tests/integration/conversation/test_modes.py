"""Covers AC-F006-030, 031, 032, 033 (recorded modes) and the delivery part of 002 and 027:
TC-F006-030..033. The same scripted synthetic scenarios run through the run service once per
delivery mode. The backend result must be identical: state transitions, applicability decisions,
accepted answers, corrections, mandatory completion checks, dispositions and every directive
returned. Only what a model is told differs, and that is checked against the rule of each mode.

No model is called and none is simulated beyond scripted tool calls: nothing here says how a real
model behaves in any mode."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.clock import FakeClock
from callbacksurvey.core.db import Database
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.conversation import context as contexts
from callbacksurvey.modules.conversation import service
from tests.support import m3
from tests.support.cp04 import CU_A, CU_B, CU_C, CU_D, DECLINE, UNCLEAR, ServiceConv
from tests.unit.conversation.test_engine_golden import PSV_A, PSV_B, SFU_C

pytestmark = pytest.mark.db
MODES = ("STEP_BY_STEP", "FULL_WORKFLOW", "HYBRID")
GENERAL_A = {k: v for k, v in PSV_A.items() if not k.startswith(("nftf", "enhanced"))}
SFU_D = {
    "opening.good_time": True,
    "verification.display_name": "Rajesh Kumar",
    "service.issue_resolved": True,
    "service.satisfaction_score": 9,
    "service.contact_again": "YES_EMAIL",
    "conclusion.anything_else": "No.",
}


def first(replies: dict[str, Any], n: int) -> dict[str, Any]:
    return {k: replies[k] for k in list(replies)[:n]}


HIGH = {**SFU_C, "service.issue_resolved": True, "service.satisfaction_score": 7}
NOT_REPLACED = {**GENERAL_A, "replacement.replaced_existing": False}
# (scenario of cp04-conversation-scenarios.md, survey, customer, steps)
SCENARIOS: list[tuple[str, str, dict[str, Any], list[tuple[Any, ...]]]] = [
    ("S-01 insurance, several modules, completed", "PSV_ILP_NFTF", CU_A, [("run", PSV_A)]),
    ("S-02 service follow-up, completed", "SFU_STANDARD", CU_C, [("run", SFU_C)]),
    ("S-03 conditional modules do not apply", "PSV_GENERAL", CU_B, [("run", PSV_B)]),
    (
        "S-04 verification fails",
        "PSV_GENERAL",
        CU_B,
        [
            ("run", {"opening.good_time": True}),
            ("answer", "William Lim"),
            ("answer", "William Lim"),
        ],
    ),
    (
        "S-05 callback requested",
        "SFU_STANDARD",
        CU_C,
        [
            ("run", first(SFU_C, 3)),
            ("call", "request_callback", {"preferred_time_text": "tomorrow afternoon"}),
        ],
    ),
    (
        "S-06 opt-out",
        "SFU_STANDARD",
        CU_C,
        [("run", first(SFU_C, 3)), ("call", "record_opt_out", {})],
    ),
    (
        "S-07 not a good time at the opening",
        "SFU_STANDARD",
        CU_C,
        [("run", {"opening.good_time": False})],
    ),
    (
        "S-08 a corrected answer",
        "SFU_STANDARD",
        CU_C,
        [
            ("run", first(HIGH, 4)),
            ("correct", "service.satisfaction_score", 5),
            ("run", {**HIGH, "service.what_could_improve": "Faster replies."}),
        ],
    ),
    (
        "S-09 a mandatory question stays unclear",
        "SFU_STANDARD",
        CU_C,
        [("run", {**SFU_C, "service.issue_resolved": UNCLEAR})],
    ),
    (
        "S-10 an essential question is declined",
        "PSV_GENERAL",
        CU_B,
        [("run", {**PSV_B, "purchase.purchase_confirmed": DECLINE})],
    ),
    (
        "S-11 stale, replayed and misdirected tool calls",
        "SFU_STANDARD",
        CU_C,
        [
            ("run", first(SFU_C, 2)),
            ("answer", False),
            ("stale",),
            ("replay",),
            ("wrong_state",),
            ("completion",),
            ("run", SFU_C),
        ],
    ),
    (
        "S-12 applicability cannot be decided (calculated field)",
        "SFU_PRIORITY",
        CU_D,
        [("run", SFU_D)],
    ),
    (
        "S-13 completion refused: mandatory unresolved",
        "PSV_GENERAL",
        CU_A,
        [("run", {**GENERAL_A, "replacement.replaced_existing": DECLINE})],
    ),
    (
        "S-15 a correction makes a mandatory question apply",
        "PSV_GENERAL",
        CU_A,
        [
            ("run", {k: v for k, v in NOT_REPLACED.items() if k != "conclusion.anything_else"}),
            ("correct", "replacement.replaced_existing", True),
            ("completion",),
            ("run", GENERAL_A),
        ],
    ),
    (
        "silence reported by the channel",
        "SFU_STANDARD",
        CU_C,
        [("run", first(SFU_C, 3)), ("channel", "SILENCE")],
    ),
    (
        "a person is asked for",
        "PSV_GENERAL",
        CU_A,
        [
            ("run", first(GENERAL_A, 4)),
            ("call", "request_human_handoff", {"reason": "CUSTOMER_REQUEST"}),
        ],
    ),
]


async def play(conv: ServiceConv, steps: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
    """Send the script. Returns every tool result, in order."""
    results: list[dict[str, Any]] = []
    sent: dict[str, Any] = {}

    async def send(call: dict[str, Any]) -> None:
        nonlocal sent
        sent = call
        results.append(await conv.send(call))

    for step in steps:
        kind = step[0]
        alias = conv.last["directive"]["state_id"]
        if kind == "run":
            before = conv.n
            await conv.run(step[1])
            results.append({"ran": conv.n - before, **conv.last})
        elif kind == "answer":
            await send(
                conv.build("submit_answer", state_id=alias, status="ANSWERED", value=step[1])
            )
        elif kind == "call":
            await send(conv.build(step[1], **step[2]))
        elif kind == "correct":
            target = conv.aliases[f"step:{step[1]}"]
            await send(
                conv.build(
                    "submit_answer",
                    state_id=target,
                    status="ANSWERED",
                    value=step[2],
                    correction=True,
                )
            )
        elif kind == "stale":  # a call prepared for a turn that has passed
            await send(
                conv.build(
                    "submit_answer", token="t-0002", state_id=alias, status="ANSWERED", value=1
                )
            )
        elif kind == "replay":  # the last accepted call again, unchanged
            accepted = {**sent, "turn_token": sent["turn_token"]}
            results.append(await conv.send(accepted))
        elif kind == "wrong_state":  # an answer for a question that is not the current one
            other = conv.aliases["step:conclusion.anything_else"]
            await send(conv.build("submit_answer", state_id=other, status="ANSWERED", value="x"))
        elif kind == "completion":  # the agent tries to finish early
            await send(conv.build("request_completion"))
        elif kind == "channel":
            async with conv.database.unit_of_work() as s:
                out = await service.channel_event(await conv.ctx(s), conv.run_id, step[1])
            conv.last = out
            results.append(out)
    return results


async def outcome(database: Database, conv: ServiceConv) -> dict[str, Any]:
    """Everything the backend decided and stored for a run, without what depends on the mode."""
    async with database.unit_of_work() as s:
        ctx = await conv.ctx(s)
        loaded = await service.load(ctx, conv.run_id)
        events = await service.events(ctx, conv.run_id)
        revisions = await service.revisions(ctx, conv.run_id)
        summary = await service.summary(ctx, conv.run_id)
    engine_events = [e for e in events if not e.event_type.startswith("CONTEXT_")]
    run = loaded.run
    return {
        "transitions": [
            (e.state_from, e.state_to, e.details.get("transition"))
            for e in engine_events
            if e.event_type == "STATE_TRANSITIONED"
        ],
        "events": [(e.event_type, e.result, e.result_code, e.tool_name) for e in engine_events],
        "revisions": [
            (
                r["question_key"],
                r["revision_no"],
                r["answer_status"],
                r["answer"],
                r["applicability"],
                r["applicability_cause"],
                r["revision_reason"],
            )
            for r in revisions
        ],
        "applicability": loaded.state["applicability"],
        "answers": loaded.values["answers"],
        "state": loaded.state,
        "summary": summary,
        "run": (
            run.status,
            run.conversation_disposition,
            run.end_reason,
            run.verification_status,
            run.unresolved_count,
            run.mandatory_declined_count,
            run.current_state_id,
            run.state_version,
        ),
        "delivered": [e.details for e in events if e.event_type == "CONTEXT_DELIVERED"],
        "accepted": sum(1 for e in engine_events if e.result == "ACCEPTED"),
        "verified": loaded.state["gates"]["identity"] == "PASSED",
        "modes": (run.requested_delivery_mode, run.delivery_mode),
    }


def comparable(result: dict[str, Any]) -> dict[str, Any]:
    return {
        k: result.get(k)
        for k in (
            "result",
            "outcome",
            "error_code",
            "errors",
            "directive",
            "turn_token",
            "state_version",
            "ran",
        )
    }


def assert_equivalent(
    name: str, seen: dict[str, dict[str, Any]], directives: dict[str, list[dict[str, Any]]]
) -> None:
    """Identical backend result in the three modes; only what a model is told differs, and that
    follows each mode's rule exactly."""
    base = seen["STEP_BY_STEP"]
    assert base["transitions"], name
    for mode in ("FULL_WORKFLOW", "HYBRID"):
        for part in (
            "transitions",
            "events",
            "revisions",
            "applicability",
            "answers",
            "state",
            "summary",
            "run",
        ):
            assert seen[mode][part] == base[part], (name, mode, part)
        assert directives[mode] == directives["STEP_BY_STEP"], (name, mode)  # every tool result
    # What differs is only what a model is told, and it follows each mode's rule exactly.
    step, full, hybrid = (seen[m]["delivered"] for m in MODES)
    assert step[0]["kind"] == "SESSION_START"
    assert len(step) == len(hybrid)  # a directive after every accepted action
    assert not any(d["release"] for d in step) or base["verified"]
    releases = 1 if base["verified"] else 0
    assert sum(1 for d in hybrid if d["release"]) == releases
    assert [(d["kind"], d["release"]) for d in full] == [("SESSION_START", False)] + [
        ("UPDATE", True)
    ] * releases  # nothing is pushed except the one release
    assert all(
        d["delivery_mode"] == m
        for m, ds in zip(MODES, (step, full, hybrid), strict=True)
        for d in ds
    )
    assert full[0]["approx_tokens"] > step[0]["approx_tokens"]
    assert hybrid[0]["approx_tokens"] > full[0]["approx_tokens"]


@pytest.mark.parametrize(
    ("name", "code", "customer", "steps"), SCENARIOS, ids=[s[0] for s in SCENARIOS]
)
async def test_the_three_modes_give_the_same_backend_result(
    api: httpx.AsyncClient,
    database: Database,
    clock: FakeClock,
    name: str,
    code: str,
    customer: dict[str, Any],
    steps: list[tuple[Any, ...]],
) -> None:
    await m3.world(api, database)
    settings = api.app.state.settings  # type: ignore[attr-defined]
    seen: dict[str, dict[str, Any]] = {}
    directives: dict[str, list[dict[str, Any]]] = {}
    for mode in MODES:
        conv = ServiceConv(database, settings, clock)
        await conv.start(code, customer, delivery_mode=mode)
        opening = conv.last["directive"]
        results = await play(conv, steps)
        directives[mode] = [{"directive": opening}, *[comparable(r) for r in results]]
        seen[mode] = await outcome(database, conv)
        assert seen[mode]["modes"] == (mode, mode)  # requested and used are recorded
    assert_equivalent(name, seen, directives)


async def _three_modes(
    database: Database,
    settings: Any,
    clock: FakeClock,
    survey_version_id: Any,
    program_of: str,
    customer: dict[str, Any],
    replies: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """The same script on one survey version (a draft of the test schema) in the three modes."""
    from tests.support.cp04 import live_versions

    seen: dict[str, dict[str, Any]] = {}
    directives: dict[str, list[dict[str, Any]]] = {}
    for mode in MODES:
        conv = ServiceConv(database, settings, clock)
        async with database.unit_of_work() as s:
            _live, pv = await live_versions(s, program_of)
            loaded, created = await service.start_test_run(
                await conv.ctx(s), survey_version_id, pv.id, customer, delivery_mode=mode
            )
            conv.adopt(loaded)
        assert created
        opening = conv.last["directive"]
        results = await play(conv, [("run", replies)])
        directives[mode] = [{"directive": opening}, *[comparable(r) for r in results]]
        seen[mode] = await outcome(database, conv)
        assert seen[mode]["modes"] == (mode, mode)
    assert_equivalent("S-14", seen, directives)
    return seen


async def test_s14_unresolved_mandatory_section_is_the_same_in_the_three_modes(
    api: httpx.AsyncClient,
    database: Database,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-F006-031, 032 for scenario S-14 (the coverage missing at Milestone 2). No published
    fixture has a mandatory section that depends on an optional customer field, so the survey
    is a draft made HERE, through the authoring API, in the isolated test schema only: the
    general insurance survey plus one section that applies when the (optional) policy term is
    20 years or more and holds a mandatory question. No development fixture or authored
    configuration is read, changed or replaced.

    FINDING recorded by this test: the platform refuses to run such a survey at all. A section
    that compares an optional customer field without allowing for a missing value does not fit
    the program version (`SURVEY_NOT_TESTABLE`), so the exact S-14 survey cannot reach the
    engine through authored configuration. The engine's own protection is still exercised
    through the run service here by setting that fitness rule aside FOR THIS TEST ONLY."""
    from tests.support import m2
    from tests.unit.conversation.test_engine_golden import _term_check

    await m3.world(api, database)
    settings = api.app.state.settings  # type: ignore[attr-defined]
    section = next(x for x in _term_check().document["sections"] if x["alias"] == "long_term")
    draft = await m2.new_draft(api, "survey", "PSV_GENERAL")
    document = m2.clone(draft["definition_document"])
    document["sections"].insert(len(document["sections"]) - 1, section)
    draft = await m2.save(api, "survey", draft, document)
    version_id = draft["version_id"]

    async def rows() -> int:
        async with database.session() as s:
            return int(await s.scalar(text("SELECT count(*) FROM survey_runs")) or 0)

    # 1. As the platform behaves: refused before anything is stored.
    before = await rows()
    with pytest.raises(ProblemError) as refused:
        await _three_modes(database, settings, clock, version_id, "PSV_GENERAL", CU_B, PSV_B)
    assert refused.value.code == "SURVEY_NOT_TESTABLE"
    assert await rows() == before
    # 2. With the fitness rule set aside in this test: the engine never completes it, and the
    #    three modes agree on everything.
    monkeypatch.setattr("callbacksurvey.modules.surveys.linter.unsatisfied", lambda _c, _p: [])
    seen = await _three_modes(database, settings, clock, version_id, "PSV_GENERAL", CU_B, PSV_B)
    for mode in MODES:  # CU_B was sent without a policy term
        assert seen[mode]["run"][:3] == ("INCOMPLETE", "INCOMPLETE", "MANDATORY_UNRESOLVED")
        assert seen[mode]["applicability"]["section:long_term"] == {
            "result": "UNRESOLVED",
            "reason": "CONDITION_UNKNOWN",
            "cause": "INFORMATION_MISSING",
        }
        assert seen[mode]["summary"]["mandatory_unresolved"] == ["step:long_term.term_understood"]
    async with database.session() as s:
        drafts = await s.scalar(
            text(
                "SELECT count(*) FROM conversation_workflow_snapshots WHERE source_state = 'DRAFT'"
            )
        )
    assert drafts == 1  # one immutable snapshot for the one draft content, in the test schema


async def test_s14_as_it_can_be_authored_a_mandatory_section_on_a_calculated_field(
    api: httpx.AsyncClient, database: Database, clock: FakeClock
) -> None:
    """The S-14 situation as an author can actually create it, with no rule set aside: a section
    that depends on a calculated field, holding a mandatory question, for a customer whose
    record leaves the calculated field unresolved. A draft of the priority follow-up survey made
    through the authoring API in the test schema. The conversation is never completed, and the
    three modes agree."""
    from tests.support import m2

    await m3.world(api, database)
    settings = api.app.state.settings  # type: ignore[attr-defined]
    draft = await m2.new_draft(api, "survey", "SFU_PRIORITY")
    document = m2.clone(draft["definition_document"])
    # Placed straight after verification, where no authored route can pass over it (the
    # platform refuses a survey whose route skips a mandatory question).
    index = next(i for i, x in enumerate(document["sections"]) if x["alias"] == "service")
    document["sections"].insert(
        index,
        {
            "alias": "urgent",
            "inline": {
                "kind": "STANDARD",
                "title": "Priority follow-up (synthetic test fixture)",
                "applicable_if": {
                    "fact": "derived:follow_up_priority",
                    "op": "eq",
                    "value": "PRIORITY",
                },
                "steps": [
                    {
                        "key": "manager_call_wanted",
                        "title": "Wants a call from a manager first",
                        "type": "YES_NO",
                        "prompt": {"en": "Would you like a manager to call you about this?"},
                        "wording_mode": "PARAPHRASE",
                        "required": True,
                        "clarification": {"max": 1},
                        "on_decline": "CONTINUE",
                    }
                ],
            },
        },
    )
    draft = await m2.save(api, "survey", draft, document)
    seen = await _three_modes(
        database, settings, clock, draft["version_id"], "SFU_PRIORITY", CU_D, SFU_D
    )
    for mode in MODES:  # CU_D has no previous score: the calculated field is unresolved
        assert seen[mode]["run"][:3] == ("INCOMPLETE", "INCOMPLETE", "MANDATORY_UNRESOLVED")
        assert seen[mode]["applicability"]["section:urgent"]["result"] == "UNRESOLVED"
        assert seen[mode]["applicability"]["section:urgent"]["cause"] == "INFORMATION_MISSING"
        assert seen[mode]["summary"]["mandatory_unresolved"] == ["step:urgent.manager_call_wanted"]


async def test_the_delivered_context_is_what_the_mode_defines_and_reads_change_nothing(
    api: httpx.AsyncClient, database: Database, clock: FakeClock
) -> None:
    await m3.world(api, database)
    settings = api.app.state.settings  # type: ignore[attr-defined]
    conv = ServiceConv(database, settings, clock)
    async with database.unit_of_work() as s:
        from tests.support.cp04 import live_versions

        sv, pv = await live_versions(s, "SFU_STANDARD")
        loaded, _ = await service.start_test_run(
            await conv.ctx(s), sv.id, pv.id, CU_C, delivery_mode="HYBRID"
        )
        conv.adopt(loaded)
        start = loaded.context
    assert start is not None
    assert (start["delivery_mode"], start["kind"]) == ("HYBRID", "SESSION_START")
    assert start["workflow"]["release"] == "BEFORE_VERIFICATION"
    assert start["current"] == conv.last["directive"]
    await conv.run(first(SFU_C, 4))
    before = await outcome(database, conv)
    async with database.unit_of_work() as s:
        ctx = await conv.ctx(s)
        read = {m: await service.context(ctx, conv.run_id, mode=m) for m in MODES}
        update = await service.context(
            ctx, conv.run_id, mode="FULL_WORKFLOW", kind="UPDATE", release=True
        )
        with pytest.raises(contexts.ContextBudgetExceededError):
            await service.context(ctx, conv.run_id, mode="HYBRID", budget_tokens=10)
    after = await outcome(database, conv)
    assert after == before  # a read in any mode changes nothing about the run
    assert read["HYBRID"]["workflow"]["release"] == "VERIFIED"
    assert read["STEP_BY_STEP"]["current"] == read["HYBRID"]["current"]
    assert "current" not in read["FULL_WORKFLOW"]
    assert update["workflow"]["release"] == "VERIFIED"
    recorded = before["delivered"][0]
    assert recorded["context_hash"] == start["context_hash"]  # the hash stored is of this context
    assert recorded["approx_tokens"] == start["size"]["approx_tokens"]
    assert [x["purpose"] for x in start["current"]["say"]][:2] == ["greeting", "purpose"]


async def test_budget_exceeded_is_refused_or_falls_back_only_when_permitted(
    api: httpx.AsyncClient, database: Database, clock: FakeClock
) -> None:
    """AC-F006-030. Nothing is shortened; the fallback is explicit and recorded."""
    await m3.world(api, database)
    settings = api.app.state.settings  # type: ignore[attr-defined]

    async def runs() -> int:
        async with database.session() as s:
            return int(await s.scalar(text("SELECT count(*) FROM survey_runs")) or 0)

    async def start(**extra: Any) -> ServiceConv:
        return await ServiceConv(database, settings, clock).start("PSV_ILP_NFTF", CU_A, **extra)

    plain = await start(delivery_mode="HYBRID")
    sizes = (await outcome(database, plain))["delivered"][0]
    count = await runs()
    # 1. too small, no fallback permitted: the run does not start
    with pytest.raises(ProblemError) as refused:
        await start(delivery_mode="HYBRID", context_budget_tokens=sizes["approx_tokens"])
    assert refused.value.code == "CONTEXT_BUDGET_EXCEEDED"
    detail = refused.value.extra
    assert detail["budget_tokens"] == sizes["approx_tokens"]
    assert detail["approx_tokens"] > sizes["approx_tokens"]  # the released workflow is counted
    assert detail["token_count_is_estimate"] is True
    assert await runs() == count
    # 2. too small, fallback permitted: runs step by step, and says so
    fallen = await start(
        delivery_mode="HYBRID", context_budget_tokens=3000, fallback_to_step_by_step=True
    )
    result = await outcome(database, fallen)
    assert result["modes"] == ("HYBRID", "STEP_BY_STEP")
    assert {d["delivery_mode"] for d in result["delivered"]} == {"STEP_BY_STEP"}
    async with database.unit_of_work() as s:
        events = await service.events(await fallen.ctx(s), fallen.run_id)
    fallback = next(e for e in events if e.event_type == "CONTEXT_MODE_FALLBACK")
    assert fallback.details["requested_delivery_mode"] == "HYBRID"
    assert fallback.details["delivery_mode"] == "STEP_BY_STEP"
    assert fallback.details["budget_tokens"] == 3000
    assert fallback.details["approx_tokens"] == detail["approx_tokens"]
    await fallen.run(PSV_A)
    assert fallen.ended == {
        "run_status": "COMPLETE",
        "conversation_disposition": "COMPLETED",
        "end_reason": "COMPLETED",
    }
    # 3. smaller than even the step-by-step context: refused, with or without the permission
    count = await runs()
    with pytest.raises(ProblemError) as tiny:
        await start(
            delivery_mode="FULL_WORKFLOW", context_budget_tokens=50, fallback_to_step_by_step=True
        )
    assert tiny.value.code == "CONTEXT_BUDGET_EXCEEDED"
    with pytest.raises(ProblemError):
        await start(
            delivery_mode="STEP_BY_STEP", context_budget_tokens=50, fallback_to_step_by_step=True
        )
    assert await runs() == count
    # 4. large enough: the requested mode is used
    roomy = await start(
        delivery_mode="FULL_WORKFLOW", context_budget_tokens=detail["approx_tokens"]
    )
    assert (await outcome(database, roomy))["modes"] == ("FULL_WORKFLOW", "FULL_WORKFLOW")
    # 5. the platform default, when nothing is said
    default = await start()
    assert (await outcome(database, default))["modes"] == ("STEP_BY_STEP", "STEP_BY_STEP")
    with pytest.raises(ProblemError) as unknown:
        await start(delivery_mode="EVERYTHING")
    assert unknown.value.code == "VALIDATION_FAILED"

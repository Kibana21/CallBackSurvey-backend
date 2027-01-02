"""Covers AC-F006-003, 007..009, 034, 035, 037..039, 041, 046, 061 (a-e, g), 065, 066, 068 and
069 (stored data): TC-F006-003, 008, 009, 034, 035, 037..039, 041, 046, 061, 065, 068. Runs
through the run service on the isolated test schema: persistence, encryption, append-only
history, idempotency, replay and recovery, and the hold and withdrawal start gate."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from callbacksurvey.core.clock import FakeClock
from callbacksurvey.core.db import Database
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.conversation import service
from callbacksurvey.modules.conversation.models import SurveyRun
from tests.support import cp04, m2, m3
from tests.support.cp02 import staff
from tests.support.cp04 import CU_A, CU_B, CU_C, ServiceConv
from tests.unit.conversation.test_engine_golden import PSV_A, PSV_B, SFU_C

pytestmark = pytest.mark.db
OPERATIONAL = (
    "callback_requests",
    "callback_cases",
    "case_assignments",
    "case_events",
    "outbox_events",
    "call_attempts",
)
SENTINELS = (
    "Nur Aisyah",
    "SR-204518",
    "refund took three weeks",
    "tomorrow after six",
    "Tan Mei Ling",
    "60000",
)


async def counts(database: Database, tables: tuple[str, ...]) -> dict[str, int]:
    async with database.session() as s:
        return {t: int(await s.scalar(text(f"SELECT count(*) FROM {t}")) or 0) for t in tables}  # noqa: S608


async def world(api: httpx.AsyncClient, database: Database, clock: FakeClock) -> ServiceConv:
    await m3.world(api, database)
    return ServiceConv(database, api.app.state.settings, clock)  # type: ignore[attr-defined]


async def clear_text(database: Database, run_id: uuid.UUID) -> str:
    """Everything stored in clear for a run: every non-binary column of its three tables."""
    async with database.session() as s:
        parts = []
        for table, key in (
            ("survey_runs", "id"),
            ("survey_run_events", "run_id"),
            ("response_revisions", "run_id"),
        ):
            rows = await s.execute(
                text(
                    f"SELECT (to_jsonb(t) - 'protected_document' - 'protected_details' "  # noqa: S608
                    f"- 'answer_document' - 'wrapped_dek')::text FROM {table} t WHERE {key} = :r"
                ),
                {"r": run_id},
            )
            parts += [r[0] for r in rows]
        return "\n".join(parts)


async def test_a_run_is_recorded_completely_encrypted_and_isolated(
    api: httpx.AsyncClient, database: Database, clock: FakeClock
) -> None:
    conv = await world(api, database, clock)
    before = await counts(database, OPERATIONAL)
    await conv.start("SFU_STANDARD", CU_C)
    first = {**SFU_C, "service.issue_resolved": True, "service.satisfaction_score": 7}
    await conv.run({k: first[k] for k in list(first)[:4]})
    assert conv.key == "service.contact_again"  # score 7: "what could be better" did not apply
    alias = conv.aliases["step:service.satisfaction_score"]
    out = await conv.call(
        "submit_answer", state_id=alias, status="ANSWERED", value=4, correction=True
    )
    assert out["outcome"] == "ANSWER_REVISED"
    await conv.run(first)
    assert conv.ended == {
        "run_status": "COMPLETE",
        "conversation_disposition": "COMPLETED",
        "end_reason": "COMPLETED",
    }
    run = await conv.row()
    # --- the run record (AC-F006-034) ---------------------------------------------------------
    assert (run.run_kind, run.channel, run.case_id, run.attempt_id) == (
        "PLAYGROUND",
        "TEXT_SIMULATION",
        None,
        None,
    )
    assert (run.status, run.conversation_disposition, run.end_reason) == (
        "COMPLETE",
        "COMPLETED",
        "COMPLETED",
    )
    assert (run.requested_delivery_mode, run.delivery_mode) == ("STEP_BY_STEP", "STEP_BY_STEP")
    assert (run.verification_status, run.evidence_status) == ("PASSED", "NOT_REQUIRED")
    assert run.ended_at is not None
    assert run.current_state_id == "end:COMPLETED"
    assert run.is_synthetic
    assert run.test_only
    assert len(run.snapshot_hash) == 64
    assert (run.mandatory_declined_count, run.unresolved_count) == (0, 0)
    async with database.unit_of_work() as s:
        ctx = await conv.ctx(s)
        events = await service.events(ctx, conv.run_id)
        revisions = await service.revisions(ctx, conv.run_id)
        summary = await service.summary(ctx, conv.run_id)
        replayed_state, replayed_values = await service.replay(ctx, conv.run_id)
        stored = await service.load(ctx, conv.run_id)
    assert [e.seq for e in events] == list(range(1, len(events) + 1))  # gapless, in order
    assert events[0].event_type == "RUN_STARTED"
    # Milestone 2: after every accepted action the context delivered in the run's mode is
    # recorded by hash and size. It follows the engine's own events and is not one of them.
    delivered = [e for e in events if e.event_type == "CONTEXT_DELIVERED"]
    assert [e for e in events if e not in delivered][-1].event_type == "RUN_ENDED"
    assert events[-1] is delivered[-1]
    assert delivered[0].details["kind"] == "SESSION_START"
    assert {e.details["delivery_mode"] for e in delivered} == {"STEP_BY_STEP"}
    assert all(len(e.details["context_hash"]) == 64 for e in delivered)
    kinds = {e.event_type for e in events}
    assert {
        "TOOL_EXECUTED",
        "ANSWER_RECORDED",
        "ANSWER_REVISED",
        "POSITION_RECOMPUTED",
        "STATE_TRANSITIONED",
        "GATE_EVALUATED",
        "MESSAGE_DELIVERED",
        "FIELDS_RELEASED",
        "STEP_SKIPPED",
    } <= kinds
    hops = [
        (e.state_from, e.state_to, e.details["transition"])
        for e in events
        if e.event_type == "STATE_TRANSITIONED"
    ]
    assert ("gate:identity", "section:service", "GATE_PASS") in hops
    assert all(
        e.call_id and e.idempotency_key and e.arguments_hash
        for e in events
        if e.event_type == "TOOL_EXECUTED"
    )
    # --- responses: append-only revisions; the correction keeps the first answer ---------------
    score = [r for r in revisions if r["question_key"] == "service.satisfaction_score"]
    assert [(r["revision_no"], r["answer"]["value"], r["revision_reason"]) for r in score] == [
        (1, 7, "INITIAL"),
        (2, 4, "CUSTOMER_CORRECTION"),
    ]
    assert score[1]["supersedes_revision_id"] == score[0]["id"]
    skipped = [r for r in revisions if r["question_key"] == "service.what_could_improve"]
    assert [(r["answer_status"], r["applicability"], r["revision_reason"]) for r in skipped] == [
        ("NOT_APPLICABLE", "DOES_NOT_APPLY", "APPLICABILITY_RECORDED"),
        ("ANSWERED", "APPLIES", "INITIAL"),
    ]
    assert summary["how_it_ended"]["run_status"] == "COMPLETE"
    assert [q["question"] for q in summary["questions_asked"]] == list(SFU_C)
    verification = summary["questions_asked"][1]
    assert verification["result"] == "MATCHED"
    assert "answer" not in verification
    # --- encryption: nothing the customer said is stored in clear (AC-F006-039) ----------------
    clear = await clear_text(database, conv.run_id)
    assert not [v for v in SENTINELS if v in clear]
    for blob in [
        run.protected_document,
        *[e.protected_details for e in events if e.protected_details],
    ]:
        assert not any(v.encode() in blob for v in SENTINELS)
    assert (
        json.dumps(stored.values["answers"]["service.what_could_improve"])
        == '"The refund took three weeks."'
    )
    assert stored.variables == CU_C
    # --- replay from the event log alone gives the stored state (AC-F006-037) ------------------
    assert replayed_state == {k: v for k, v in run.state_document.items() if k != "replayed_calls"}
    assert replayed_values == stored.values
    # --- history cannot be rewritten (AC-F006-035) ---------------------------------------------
    for statement in (
        "UPDATE survey_run_events SET result_code = 'X'",
        "DELETE FROM survey_run_events",
        "UPDATE response_revisions SET answer_status = 'ANSWERED'",
        "DELETE FROM response_revisions",
        "TRUNCATE response_revisions CASCADE",
    ):
        async with database.session() as s:
            with pytest.raises(DBAPIError, match="APPEND_ONLY"):
                await s.execute(text(statement))
    # a text simulation can never hold an operational evidence status (AC-F006-065)
    async with database.session() as s:
        with pytest.raises(DBAPIError, match="evidence_status"):
            await s.execute(text("UPDATE survey_runs SET evidence_status = 'COMPLETE'"))
    # no business outcome exists anywhere (AC-F006-038)
    async with database.session() as s:
        columns = await s.execute(
            text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = "
                "current_schema() AND table_name IN ('survey_runs', 'survey_run_events', "
                "'response_revisions', 'conversation_workflow_snapshots')"
            )
        )
        assert not [c[0] for c in columns if "outcome" in c[0]]
    assert not any(word in clear for word in ('"PASS"', "ESCALATE", '"REVIEW"'))
    # --- isolation: a test touches no case, attempt, event or outbox row (AC-F006-046) ---------
    assert await counts(database, OPERATIONAL) == before
    async with database.session() as s:
        audits = await s.execute(
            text("SELECT action FROM audit_events WHERE entity_ref = :r ORDER BY sequence"),
            {"r": str(conv.run_id)},
        )
        assert [a[0] for a in audits] == ["conversation.run.started", "conversation.run.ended"]


async def test_insurance_conversation_and_a_refused_completion_through_the_service(
    api: httpx.AsyncClient, database: Database, clock: FakeClock, capsys: Any
) -> None:
    """The demonstration of the Milestone 1 evidence: one complete synthetic insurance
    conversation, and one where completion is correctly refused (S-13)."""
    conv = await world(api, database, clock)
    await conv.start("PSV_ILP_NFTF", CU_A)
    await conv.run(PSV_A)
    assert conv.ended == {
        "run_status": "COMPLETE",
        "conversation_disposition": "COMPLETED",
        "end_reason": "COMPLETED",
    }
    run = await conv.row()
    assert (run.verification_status, run.evidence_status) == (
        "PASSED",
        "NOT_AVAILABLE_IN_SIMULATION",
    )
    assert run.unresolved_count == 1  # one optional question could not be decided
    clear = await clear_text(database, conv.run_id)
    assert not [v for v in SENTINELS if v in clear]
    assert "tan mei ling" not in clear.lower()
    refused = ServiceConv(database, conv.settings, clock)
    await refused.start("PSV_GENERAL", CU_A)
    general = {k: v for k, v in PSV_A.items() if not k.startswith(("nftf", "enhanced"))}
    await refused.run({k: general[k] for k in list(general)[:8]})
    assert refused.key == "replacement.replaced_existing"
    await refused.call(
        "submit_answer", state_id=refused.last["directive"]["state_id"], status="DECLINED"
    )
    out = await refused.call("request_completion")
    assert (out["result"], out["error_code"]) == ("REJECTED", "COMPLETION_REQUIREMENTS_OUTSTANDING")
    assert out["directive"]["outstanding_mandatory"] == [
        refused.aliases["step:replacement.downsides_explained"]
    ]
    await refused.run(general)
    assert refused.ended == {
        "run_status": "INCOMPLETE",
        "conversation_disposition": "INCOMPLETE",
        "end_reason": "MANDATORY_UNRESOLVED",
    }
    row = await refused.row()
    assert (row.status, row.end_reason, row.verification_status) == (
        "INCOMPLETE",
        "MANDATORY_UNRESOLVED",
        "PASSED",
    )
    async with database.unit_of_work() as s:
        ctx = await refused.ctx(s)
        summary = await service.summary(ctx, refused.run_id)
        state, values = await service.replay(ctx, refused.run_id)
        assert state == {k: v for k, v in row.state_document.items() if k != "replayed_calls"}
        assert values == (await service.load(ctx, refused.run_id)).values
    assert summary["mandatory_unresolved"] == ["step:replacement.downsides_explained"]
    assert [q["cause"] for q in summary["could_not_be_decided"] if q.get("mandatory")] == [
        "DEPENDS_ON_ANSWERS"
    ]
    with capsys.disabled():
        print("\nCP-04 M1 demonstration (synthetic; test schema): PSV_ILP_NFTF, customer CU-A")
        for line in conv.said:
            print("  A:", line[:110])
        print(
            "  ended:",
            conv.ended,
            "| verification:",
            run.verification_status,
            "| evidence:",
            run.evidence_status,
        )
        print("Refused completion (PSV_GENERAL, replacement question declined):", refused.ended)
        print(
            "  could not be decided:",
            [(q.get("question"), q["cause"]) for q in summary["could_not_be_decided"]],
        )


async def test_idempotency_matrix(
    api: httpx.AsyncClient, database: Database, clock: FakeClock
) -> None:
    """AC-F006-041, 061: duplicate call; reused call id with other arguments; duplicate start;
    stale token; a rejected call repeated; a late result. A replay never moves backwards."""
    conv = await world(api, database, clock)
    request = uuid.uuid4()
    await conv.start("SFU_STANDARD", CU_C, client_request_id=request)
    first = conv.run_id
    again = ServiceConv(database, conv.settings, clock)
    await again.start("SFU_STANDARD", CU_C, client_request_id=request)  # (c) duplicate start
    assert again.run_id == first
    async with database.session() as s:
        assert await s.scalar(text("SELECT count(*) FROM survey_runs")) == 1
    other = ServiceConv(database, conv.settings, clock)
    with pytest.raises(ProblemError) as conflict:
        await other.start(
            "SFU_STANDARD",
            CU_B | {"campaign_code": "X"} if False else {**CU_C, "campaign_code": "OTHER"},
            client_request_id=request,
        )
    assert conflict.value.code == "IDEMPOTENCY_CONFLICT"
    await conv.run({k: SFU_C[k] for k in list(SFU_C)[:2]})
    assert conv.key == "service.issue_resolved"
    early = conv.build(
        "submit_answer", state_id=conv.last["directive"]["state_id"], status="ANSWERED", value=False
    )
    out = await conv.send(early)
    assert (out["result"], out["outcome"]) == ("ACCEPTED", "ANSWER_RECORDED")
    dup = await conv.send(early)  # (a) the same call again
    assert (dup["result"], dup["outcome"]) == ("REPLAYED", "ANSWER_RECORDED")
    assert dup["turn_token"] == out["turn_token"]
    assert dup["directive"]["state_id"] == out["directive"]["state_id"]
    different = {**early, "args": {**early["args"], "value": True}}
    clash = await conv.send(different)  # (b) same call id, different arguments
    assert (clash["result"], clash["error_code"]) == ("REJECTED", "CALL_ID_CONFLICT")
    stale = conv.build(
        "submit_answer",
        token=early["turn_token"],
        state_id=early["args"]["state_id"],
        status="ANSWERED",
        value=True,
    )
    late = await conv.send(stale)  # (d) and (g): a call that still believes the old turn
    assert (late["result"], late["error_code"]) == ("REJECTED", "STALE_STATE")
    assert late["directive"]["state_id"] == conv.aliases["step:service.satisfaction_score"]
    bad = conv.build(
        "submit_answer", state_id=late["directive"]["state_id"], status="ANSWERED", value=14
    )
    rejected = await conv.send(bad)
    assert rejected["error_code"] == "INVALID_ANSWER"
    counter = (await conv.row()).state_document["rejected"]
    repeated = await conv.send(bad)  # (e) the rejected call, unchanged: same answer, counted once
    assert (repeated["result"], repeated["error_code"]) == ("REJECTED", "INVALID_ANSWER")
    assert (await conv.row()).state_document["rejected"] == counter
    fixed = await conv.call(
        "submit_answer", state_id=late["directive"]["state_id"], status="ANSWERED", value=4
    )
    assert fixed["result"] == "ACCEPTED"
    await conv.run(SFU_C)
    assert conv.ended is not None
    assert conv.ended["run_status"] == "COMPLETE"
    # an early call replayed after the conversation has moved on, and after it has ended:
    # it reports what it did then, with the directive as it is NOW. Nothing earlier comes back.
    replay = await conv.send(early)
    assert (replay["result"], replay["outcome"]) == ("REPLAYED", "ANSWER_RECORDED")
    assert replay["directive"]["phase"] == "ENDED"
    assert replay["directive"]["say"] == []
    assert "Was your request fully resolved" not in json.dumps(replay)
    async with database.unit_of_work() as s:
        ctx = await conv.ctx(s)
        revisions = await service.revisions(ctx, conv.run_id)
        events = await service.events(ctx, conv.run_id)
        state, _values = await service.replay(ctx, conv.run_id)
    resolved = [r for r in revisions if r["question_key"] == "service.issue_resolved"]
    assert [(r["revision_no"], r["answer"]["value"]) for r in resolved] == [
        (1, False)
    ]  # one effect
    executed = [e for e in events if e.call_id == early["call_id"]]
    assert [(e.event_type, e.result_code) for e in executed] == [
        ("TOOL_EXECUTED", "ANSWER_RECORDED"),
        ("TOOL_REJECTED", "CALL_ID_CONFLICT"),
    ]
    row = await conv.row()
    assert (
        row.state_document["replayed_calls"] == 3
    )  # the duplicate, the repeated rejection, the late replay
    assert state == {k: v for k, v in row.state_document.items() if k != "replayed_calls"}


async def test_recovery_after_interruption_and_expiry(
    api: httpx.AsyncClient, database: Database, clock: FakeClock
) -> None:
    """AC-F006-037: a run interrupted mid-conversation continues at the same question with the
    same counters; an unfinished run past its idle limit is closed as interrupted when read."""
    conv = await world(api, database, clock)
    await conv.start("SFU_STANDARD", CU_C)
    await conv.run({k: SFU_C[k] for k in list(SFU_C)[:2]})
    alias = conv.last["directive"]["state_id"]
    await conv.call("request_clarification", state_id=alias, reason="UNCLEAR")
    token = conv.last["turn_token"]
    # a new process: nothing is kept in memory; everything comes from the database
    resumed = ServiceConv(database, conv.settings, clock)
    async with database.unit_of_work() as s:
        loaded = await service.read(await resumed.ctx(s), conv.run_id)
        resumed.adopt(loaded)
        assert loaded.state["clarifications"] == {"step:service.issue_resolved": 1}
        assert loaded.state["position"] == "step:service.issue_resolved"
    assert resumed.last["turn_token"] == token
    assert resumed.last["directive"]["question"]["clarifications_left"] == 0
    resumed.n = 50
    assert (await resumed.answer(True))["result"] == "ACCEPTED"
    clock.advance(61 * 60)
    async with database.unit_of_work() as s:
        ctx = await resumed.ctx(s)
        expired = await service.read(ctx, conv.run_id)
        assert expired.state["ended"]["end_reason"] == "INTERRUPTED"
        state, _ = await service.replay(ctx, conv.run_id)
        assert state == expired.state
    row = await conv.row()
    assert (row.status, row.conversation_disposition, row.end_reason) == (
        "INCOMPLETE",
        "INCOMPLETE",
        "INTERRUPTED",
    )
    out = await resumed.answer(5)
    assert out["error_code"] == "RUN_ENDED"


async def test_invalid_customer_and_unknown_versions_are_refused_without_a_run(
    api: httpx.AsyncClient, database: Database, clock: FakeClock
) -> None:
    conv = await world(api, database, clock)
    broken = {**CU_C, "service_request": {"category": "BILLING"}, "nickname": "x"}
    with pytest.raises(ProblemError) as invalid:
        await conv.start("SFU_STANDARD", broken)
    assert invalid.value.code == "VALIDATION_FAILED"
    assert "SR-204518" not in json.dumps(invalid.value.errors)
    with pytest.raises(ProblemError) as mode:
        await conv.start("SFU_STANDARD", CU_C, delivery_mode="TELEPATHY")
    assert mode.value.code == "VALIDATION_FAILED"
    async with database.unit_of_work() as s:
        ctx = await conv.ctx(s)
        with pytest.raises(ProblemError) as missing:
            await service.start_test_run(ctx, uuid.uuid4(), uuid.uuid4(), CU_C)
        assert missing.value.code == "NOT_FOUND"
        with pytest.raises(ProblemError):
            await service.load(ctx, uuid.uuid4())
        # an insurance survey cannot be run with the service program: it does not fit
        sv, _ = await cp04.live_versions(s, "PSV_GENERAL")
        _, other = await cp04.live_versions(s, "SFU_STANDARD")
        with pytest.raises(ProblemError) as unfit:
            await service.start_test_run(ctx, sv.id, other.id, CU_C)
        assert unfit.value.code == "SURVEY_NOT_TESTABLE"
    async with database.session() as s:
        assert await s.scalar(text("SELECT count(*) FROM survey_runs")) == 0


async def _case(api: httpx.AsyncClient, customer: dict[str, Any], ref: str) -> str:
    r = await m3.intake(api, m3.PSV, customer, ref)
    assert r.status_code == 201, r.text
    return str(r.json()["case_id"])


async def _pinned(database: Database, case_id: str) -> tuple[str, str]:
    """(survey version id, survey code) the case is pinned to."""
    async with database.session() as s:
        row = (
            await s.execute(
                text(
                    "SELECT survey_version_id::text, survey_code FROM case_assignments a "
                    "WHERE case_id = :c AND NOT EXISTS (SELECT 1 FROM case_assignments b "
                    "WHERE b.supersedes_id = a.id)"
                ),
                {"c": case_id},
            )
        ).one()
    return str(row[0]), str(row[1])


async def test_hold_and_withdrawal_start_gate(
    api: httpx.AsyncClient, database: Database, clock: FakeClock
) -> None:
    """AC-F006-008, 009, 068: an operational start is refused for a version on hold or
    withdrawn, in the transaction that would create the run, and leaves no row; a superseded
    pinned version still starts; a synthetic test of a held version is allowed; a hold placed
    during a run flags it."""
    conv = await world(api, database, clock)
    case_id = await _case(api, CU_A, "CP04-GATE-1")
    detail = await m3.case(api, case_id)
    assert detail["status"] == "READY"
    survey = await m2.by_code(api, "survey", "PSV_ILP_NFTF")
    version_id = survey["active_version"]["version_id"]
    sv_base = m2.SV

    async def start() -> Any:
        async with database.unit_of_work() as s:
            return await service.start_case_run(await conv.ctx(s), uuid.UUID(case_id))

    async def runs() -> int:
        async with database.session() as s:
            return int(await s.scalar(text("SELECT count(*) FROM survey_runs")) or 0)

    hold = {"reason_code": "DEFECT_FOUND", "comment": "Synthetic hold for a test"}
    r = await api.post(f"{sv_base}/{version_id}/hold", headers=staff(m3.CHK), json=hold)
    assert r.status_code == 200, r.text
    with pytest.raises(ProblemError) as refused:
        await start()
    assert (refused.value.status, refused.value.code) == (409, "SURVEY_VERSION_UNAVAILABLE")
    assert await runs() == 0
    async with database.session() as s:
        assert await s.scalar(text("SELECT count(*) FROM survey_run_events")) == 0
    # the same held version CAN be tested synthetically (owner decision Q4-5)
    held = ServiceConv(database, conv.settings, clock)
    await held.start("PSV_ILP_NFTF", CU_A)
    assert (await held.row()).run_kind == "PLAYGROUND"
    assert await runs() == 1
    r = await api.post(
        f"{sv_base}/{version_id}/hold/release",
        headers=staff(m3.CHK),
        json={"comment": "Synthetic release for a test"},
    )
    assert r.status_code == 200, r.text
    loaded = await start()
    run = loaded.run
    assert (run.run_kind, str(run.case_id), run.status) == ("ATTEMPT", case_id, "IN_PROGRESS")
    assert run.assignment_id is not None
    assert run.configuration_hash is not None
    assert str(run.survey_version_id) == version_id
    # the case's own encrypted context was used; the run holds no copy of it
    assert loaded.variables == CU_A
    protected = service._open(run, loaded.dek, "run", run.protected_document or b"")
    assert "variables" not in protected
    # a hold placed while the run is active: the synthetic run continues and is flagged
    r = await api.post(f"{sv_base}/{version_id}/hold", headers=staff(m3.CHK), json=hold)
    assert r.status_code == 200, r.text
    active = ServiceConv(database, conv.settings, clock)
    active.adopt(loaded)
    out = await active.answer("AGREED")
    assert out["result"] == "ACCEPTED"
    row = await active.row()
    assert row.version_unavailable_during_run is True
    assert row.status == "IN_PROGRESS"
    async with database.unit_of_work() as s:
        events = await service.events(await conv.ctx(s), run.id)
    flagged = [e for e in events if e.event_type == "VERSION_UNAVAILABLE_DETECTED"]
    assert len(flagged) == 1
    assert flagged[0].details == {"availability": "ON_HOLD"}
    # withdrawn: refused as well
    second = await _case(api, CU_B, "CP04-GATE-2")
    other_version, _code = await _pinned(database, second)
    live = await m2.get_version(api, "survey", other_version)
    r = await api.post(
        f"{sv_base}/{other_version}/withdraw",
        headers=staff(m3.CHK),
        json={
            "expected_row_version": live["row_version"],
            "reason_code": "INCORRECT_CONTENT",
            "comment": "Synthetic withdrawal for a test",
        },
    )
    assert r.status_code == 200, r.text
    before = await runs()
    with pytest.raises(ProblemError) as withdrawn:
        async with database.unit_of_work() as s:
            await service.start_case_run(await conv.ctx(s), uuid.UUID(second))
    assert withdrawn.value.code == "SURVEY_VERSION_UNAVAILABLE"
    assert await runs() == before
    with pytest.raises(ProblemError) as unknown:
        async with database.unit_of_work() as s:
            await service.start_case_run(await conv.ctx(s), uuid.uuid4())
    assert unknown.value.code == "NOT_FOUND"


async def test_a_case_pinned_to_a_superseded_version_still_starts_on_that_version(
    api: httpx.AsyncClient, database: Database, clock: FakeClock
) -> None:
    """AC-F006-007, 008: nothing moves a case to the newer version."""
    conv = await world(api, database, clock)
    case_id = await _case(api, CU_B, "CP04-PIN-1")
    pinned, code = await _pinned(database, case_id)
    draft = await m2.new_draft(api, "survey", code)
    document = m2.clone(
        (await m2.get_version(api, "survey", draft["version_id"]))["definition_document"]
    )
    document["metadata"]["focus"] = "A newer version published after the case was assigned."
    saved = await m2.save(api, "survey", draft, document)
    await m2.release(api, "survey", {**draft, **saved})
    assert (await m2.get_version(api, "survey", pinned))["state"] == "SUPERSEDED"
    async with database.unit_of_work() as s:
        loaded = await service.start_case_run(await conv.ctx(s), uuid.UUID(case_id))
    assert str(loaded.run.survey_version_id) == pinned
    async with database.session() as s:
        run = await s.get(SurveyRun, loaded.run.id)
        assert run is not None
        source = await s.scalar(
            text(
                "SELECT document->'source'->'survey'->>'version_id' "
                "FROM conversation_workflow_snapshots WHERE id = :i"
            ),
            {"i": run.snapshot_id},
        )
    assert source == pinned
    active = ServiceConv(database, conv.settings, clock)
    active.adopt(loaded)
    await active.run(PSV_B)
    assert active.ended is not None
    assert active.ended["run_status"] == "COMPLETE"

"""Run service (conversation-execution.md §6-§8; cp04-data-model.md).

The transactions around the pure engine: the immutable stored snapshot, the start gate for hold
and withdrawal, row locking and idempotency for every action, persistence of events and response
revisions in the same transaction as the state change, encryption of customer content, audit,
and replay of a run from its events.

Nothing here decides anything about a conversation: that is the engine's.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.core.crypto import AAD_VERSION, Keyring, open_with, seal_with
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.assignment import service as assignment
from callbacksurvey.modules.audit.writer import AuditEntry, AuditWriter
from callbacksurvey.modules.cases import service as cases
from callbacksurvey.modules.configuration import lifecycle
from callbacksurvey.modules.configuration.models import (
    Program,
    ProgramVersion,
    Survey,
    SurveyVersion,
)
from callbacksurvey.modules.configuration.schema import sha256_jcs, validate_variables
from callbacksurvey.modules.conversation import context as contexts
from callbacksurvey.modules.conversation import engine as engines
from callbacksurvey.modules.conversation import snapshot as snapshots
from callbacksurvey.modules.conversation import tools
from callbacksurvey.modules.conversation.models import (
    ConversationWorkflowSnapshot,
    ResponseRevision,
    SurveyRun,
    SurveyRunEvent,
)
from callbacksurvey.modules.surveys import linter
from callbacksurvey.modules.surveys import service as surveys
from callbacksurvey.modules.surveys.model import as_dict

IDLE_LIMIT = timedelta(minutes=60)
DEFAULT_MODE = "STEP_BY_STEP"  # platform default (owner decision D4-07)
MODES = ("STEP_BY_STEP", "FULL_WORKFLOW", "HYBRID")
ACTION_EVENTS = ("TOOL_EXECUTED", "TOOL_REJECTED", "CHANNEL_EVENT_RECEIVED")


@dataclass
class RunContext:
    """Everything one command needs."""

    session: AsyncSession
    organisation_id: uuid.UUID
    actor_type: str
    actor_ref: str
    writer: AuditWriter
    now: datetime
    keyring: Keyring
    specs_path: str = ""  # needed only to validate a draft before it is tested


@dataclass
class Loaded:
    run: SurveyRun
    engine: engines.Engine
    state: dict[str, Any]
    values: dict[str, Any]
    variables: Any
    dek: bytes
    directive: dict[str, Any]  # the authoritative next turn, as the agent must be given it
    # The context this operation delivers in the run's mode (None when the mode pushes nothing
    # for this turn, as FULL_WORKFLOW does outside the start and the release).
    context: dict[str, Any] | None = None


# ----------------------------------------------------------------------------- snapshots


async def get_or_create_snapshot(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    survey_version: SurveyVersion,
    program_version: ProgramVersion,
    now: datetime,
    specs_path: str = "",
) -> ConversationWorkflowSnapshot:
    """The one stored, immutable workflow of this survey definition for this program version
    and compiler. A published version is compiled from its frozen document only, never from
    live modules. A draft without validation errors can be tested (owner decision D4-11): it is
    compiled from what it pins now, and each different draft content gets its own immutable
    row, so a test always runs exactly what was compiled for it."""
    document = survey_version.definition_document
    if not isinstance(document, dict):
        raise ProblemError(409, "SURVEY_NOT_TESTABLE")
    survey = await session.get(Survey, survey_version.survey_id)
    program = await session.get(Program, program_version.program_id)
    if survey is None or program is None or survey.organisation_id != organisation_id:
        raise ProblemError(404, "NOT_FOUND")
    frozen = survey_version.state != "DRAFT"
    reference = linter.Program(
        input_schema=program_version.input_schema,
        program_document=program_version.program_document,
        code=program.program_code,
    )
    resolved = await surveys.resolve(
        session, organisation_id, survey.market_code, document, frozen=frozen
    )
    contract = survey_version.input_contract
    if frozen:
        definition_hash = str(survey_version.definition_hash or survey_version.content_hash)
    else:
        checked = linter.validate_survey(
            linter.SurveyInput(
                document=document,
                sections=resolved.sections,
                reference_findings=resolved.findings,
                profile=resolved.profile,
                program=reference,
                test_only=survey_version.test_only,
            ),
            specs_path,
        )
        if any(f.severity == "E" for f in checked.findings):
            raise ProblemError(409, "SURVEY_NOT_TESTABLE")
        contract = checked.input_contract
        definition_hash = sha256_jcs(
            {
                "document": document,
                "sections": [
                    {"alias": s.alias, "definition": s.definition} for s in resolved.sections
                ],
                "profile": resolved.profile,
            }
        )
    found = await _stored_snapshot(session, survey_version.id, program_version.id, definition_hash)
    if found is not None:
        return found
    if linter.unsatisfied(contract, reference):
        raise ProblemError(409, "SURVEY_NOT_TESTABLE")
    ref = as_dict(document.get("profile"))
    profile_hash = as_dict(ref.get("resolved")).get("content_hash") or sha256_jcs(
        resolved.profile or {}
    )
    try:
        compiled = snapshots.compile_workflow(
            document=document,
            sections=resolved.sections,
            profile=resolved.profile or {},
            program=reference,
            survey=snapshots.SurveySource(
                code=survey.survey_code,
                market_code=survey.market_code,
                version_no=survey_version.version_no,
                version_id=str(survey_version.id),
                definition_hash=definition_hash,
                title=survey_version.title,
                test_only=survey_version.test_only,
            ),
            program_source=snapshots.ProgramSource(
                code=program.program_code,
                market_code=program.market_code,
                version_no=program_version.version_no,
                version_id=str(program_version.id),
                input_schema_hash=program_version.input_schema_hash,
                test_only=program_version.test_only,
            ),
            profile_source=snapshots.ProfileSource(
                code=str(ref.get("profile_code")),
                version_no=int(ref.get("version_no") or 1),
                content_hash=str(profile_hash),
            ),
        )
    except snapshots.SnapshotError:
        raise ProblemError(409, "SURVEY_NOT_TESTABLE") from None
    # Two starts at the same instant both compile the same bytes; exactly one row is kept.
    await session.execute(
        insert(ConversationWorkflowSnapshot)
        .values(
            id=uuid.uuid4(),
            organisation_id=organisation_id,
            survey_version_id=survey_version.id,
            program_version_id=program_version.id,
            snapshot_schema_version=snapshots.SCHEMA_VERSION,
            compiler_version=snapshots.COMPILER_VERSION,
            snapshot_hash=compiled["integrity"]["snapshot_hash"],
            definition_hash=definition_hash,
            source_state="FROZEN" if frozen else "DRAFT",
            test_only=bool(compiled["test_only"]),
            state_count=len(compiled["states"]),
            document=compiled,
            created_at=now,
        )
        .on_conflict_do_nothing(constraint="uq_conversation_workflow_snapshots_source")
    )
    stored = await _stored_snapshot(session, survey_version.id, program_version.id, definition_hash)
    if stored is None:
        raise ProblemError(409, "CONFLICT")
    return stored


async def _stored_snapshot(
    session: AsyncSession, survey_version_id: uuid.UUID, program_version_id: uuid.UUID, h: str
) -> ConversationWorkflowSnapshot | None:
    return (
        await session.execute(
            select(ConversationWorkflowSnapshot).where(
                ConversationWorkflowSnapshot.survey_version_id == survey_version_id,
                ConversationWorkflowSnapshot.program_version_id == program_version_id,
                ConversationWorkflowSnapshot.snapshot_schema_version == snapshots.SCHEMA_VERSION,
                ConversationWorkflowSnapshot.compiler_version == snapshots.COMPILER_VERSION,
                ConversationWorkflowSnapshot.definition_hash == h,
            )
        )
    ).scalar_one_or_none()


# ----------------------------------------------------------------------------- encryption


def _aad(run_id: uuid.UUID, purpose: str, kek_id: str) -> dict[str, Any]:
    return {"run_id": str(run_id), "purpose": purpose, "kek_id": kek_id}


def _seal(run: SurveyRun, dek: bytes, purpose: str, document: Any) -> bytes:
    return seal_with(dek, document, _aad(run.id, purpose, run.kek_id))


def _open(run: SurveyRun, dek: bytes, purpose: str, blob: bytes) -> Any:
    return open_with(dek, blob, _aad(run.id, purpose, run.kek_id))


# ----------------------------------------------------------------------------- persistence


def _project(run: SurveyRun, engine: engines.Engine, state: dict[str, Any]) -> None:
    """The queryable columns of a run, from the engine's state. Codes and counters only."""
    ended = state["ended"]
    pending = state.get("outstanding") or {}
    run.state_document = state
    run.state_version = int(state["state_version"])
    run.current_state_id = state["position"]
    run.status = str(state["status"])
    run.verification_status = engine.verification_status(state)
    run.evidence_status = "NOT_AVAILABLE_IN_SIMULATION" if state["evidence"] else "NOT_REQUIRED"
    run.unresolved_count = sum(
        1 for a in state["applicability"].values() if a["result"] == "UNRESOLVED"
    )
    run.mandatory_declined_count = sum(
        1
        for q in engine.questions
        if q.get("mandatory")
        and state["answer_status"].get(q["id"].removeprefix("step:")) == "DECLINED"
    )
    if ended is not None:
        run.conversation_disposition = str(ended["conversation_disposition"])
        run.end_reason = str(ended["end_reason"])
        run.failure_code = ended.get("failure_code")
        run.mandatory_declined_count = len(pending.get("declined", []))


async def _persist(
    ctx: RunContext,
    loaded: Loaded,
    out: engines.Outcome,
    *,
    head: dict[str, Any],
    actor_kind: str,
    deliver: str = "UPDATE",
) -> None:
    """Write the head event of this operation, the engine's events and revisions, the record of
    the context delivered in the run's mode, and the run, all in the caller's transaction."""
    run, dek = loaded.run, loaded.dek
    was_ended = run.ended_at is not None
    rows: list[SurveyRunEvent] = []
    delivered = _delivery(loaded, out, deliver)
    for item in [head, *out.events, *delivered]:
        run.event_seq += 1
        details = dict(item.get("details") or {})
        protected = item.get("protected")
        rows.append(
            SurveyRunEvent(
                id=uuid.uuid4(),
                run_id=run.id,
                seq=run.event_seq,
                event_type=str(item["type"]),
                occurred_at=ctx.now,
                actor_kind=actor_kind if item is head else "SYSTEM",
                state_from=details.pop("state_from", None),
                state_to=details.pop("state_to", None),
                state_version_after=int(out.state["state_version"]),
                tool_name=item.get("tool_name"),
                call_id=item.get("call_id"),
                idempotency_key=item.get("idempotency_key"),
                arguments_hash=item.get("arguments_hash"),
                result=item.get("result"),
                result_code=item.get("result_code"),
                details=details,
                protected_details=(
                    _seal(run, dek, f"event:{run.event_seq}", protected)
                    if protected is not None
                    else None
                ),
            )
        )
    ctx.session.add_all(rows)
    await ctx.session.flush()
    for rev in out.revisions:
        previous = None
        if rev["supersedes_revision_no"] is not None:
            previous = await ctx.session.scalar(
                select(ResponseRevision.id).where(
                    ResponseRevision.run_id == run.id,
                    ResponseRevision.question_key == rev["question_key"],
                    ResponseRevision.revision_no == rev["supersedes_revision_no"],
                )
            )
        purpose = f"revision:{rev['question_key']}:{rev['revision_no']}"
        ctx.session.add(
            ResponseRevision(
                id=uuid.uuid4(),
                run_id=run.id,
                question_key=rev["question_key"],
                state_id=rev["state_id"],
                revision_no=rev["revision_no"],
                answer_status=rev["answer_status"],
                answer_type=rev["answer_type"],
                applicability=rev["applicability"],
                applicability_cause=rev["applicability_cause"],
                evidence_status=rev["evidence_status"],
                revision_reason=rev["revision_reason"],
                supersedes_revision_id=previous,
                source_event_id=rows[0].id,
                answer_document=(
                    _seal(run, dek, purpose, rev["answer"]) if rev["answer"] is not None else None
                ),
                created_at=ctx.now,
            )
        )
        await ctx.session.flush()
    _project(run, loaded.engine, out.state)
    protected_document: dict[str, Any] = {"values": out.values}
    if run.run_kind == "PLAYGROUND":
        protected_document["variables"] = loaded.variables
    run.protected_document = _seal(run, dek, "run", protected_document)
    run.updated_at = ctx.now
    if out.state["ended"] is None:
        run.expires_at = ctx.now + IDLE_LIMIT
    elif not was_ended:
        run.ended_at = ctx.now
        await ctx.writer.append(
            ctx.session,
            AuditEntry(
                action="conversation.run.ended",
                outcome="SUCCEEDED",
                actor_type=ctx.actor_type,
                actor_ref=ctx.actor_ref,
                entity_type="survey_run",
                entity_ref=str(run.id),
                details={
                    "run_id": str(run.id),
                    "run_kind": run.run_kind,
                    "status": run.status,
                    "conversation_disposition": run.conversation_disposition,
                    "end_reason": run.end_reason,
                },
            ),
        )
    await ctx.session.flush()
    loaded.state, loaded.values, loaded.directive = out.state, out.values, out.directive


def _delivery(loaded: Loaded, out: engines.Outcome, kind: str) -> list[dict[str, Any]]:
    """The context the run's delivery mode gives a model after this operation, recorded by hash
    and size. The mode changes only what a model is told: the engine, the snapshot, validation
    and persistence are the same in every mode.

    STEP_BY_STEP and HYBRID push the new directive after every accepted action. FULL_WORKFLOW
    pushes nothing after the start except the one release when verification passes; the model
    learns the current state from each tool result."""
    loaded.context = None
    if out.result != "ACCEPTED":
        return []
    engine, mode = loaded.engine, loaded.run.delivery_mode
    release = (
        kind == "UPDATE"
        and engine.gate is not None
        and loaded.state["gates"]["identity"] != "PASSED"
        and out.state["gates"]["identity"] == "PASSED"
    )
    if kind == "UPDATE" and mode == "FULL_WORKFLOW" and not release:
        return []
    context = contexts.build_context(
        engine,
        out.state,
        out.values,
        run_id=str(loaded.run.id),
        mode=mode,
        kind=kind,
        release=release,
        directive=out.directive,
    )
    loaded.context = context
    return [
        {
            "type": "CONTEXT_DELIVERED",
            "details": {
                "service_level": True,
                "delivery_mode": mode,
                "kind": kind,
                "release": release,
                "context_hash": context["context_hash"],
                "characters": context["size"]["characters"],
                "approx_tokens": context["size"]["approx_tokens"],
            },
        }
    ]


# ----------------------------------------------------------------------------- start


async def _create_run(
    ctx: RunContext,
    *,
    kind: str,
    survey_version: SurveyVersion,
    program_version: ProgramVersion,
    variables: Any,
    delivery_mode: str,
    case_id: uuid.UUID | None = None,
    assignment_id: uuid.UUID | None = None,
    configuration_hash: str | None = None,
    client_request_id: uuid.UUID | None = None,
    request_hash: str | None = None,
    context_budget_tokens: int | None = None,
    fallback_to_step_by_step: bool = False,
) -> Loaded:
    stored = await get_or_create_snapshot(
        ctx.session,
        ctx.organisation_id,
        survey_version,
        program_version,
        ctx.now,
        ctx.specs_path,
    )
    facts = engines.facts_for(
        program_version.input_schema, program_version.program_document, variables
    )
    engine = engines.Engine(stored.document, facts)
    out = engine.start()
    requested_mode = delivery_mode
    fallback: dict[str, Any] | None = None
    if context_budget_tokens is not None:
        # Decided once, before anything is stored, against the largest context the mode can
        # need. A context is never shortened: the run is refused, or (only where the request
        # explicitly permits it) it runs step by step and the fallback is recorded.
        size = contexts.largest_context(engine, run_id=str(uuid.uuid4()), mode=requested_mode)
        if size["approx_tokens"] > context_budget_tokens:
            step = contexts.largest_context(engine, run_id=str(uuid.uuid4()), mode=DEFAULT_MODE)
            usable = (
                fallback_to_step_by_step
                and requested_mode != DEFAULT_MODE
                and step["approx_tokens"] <= context_budget_tokens
            )
            if not usable:
                raise ProblemError(
                    409,
                    "CONTEXT_BUDGET_EXCEEDED",
                    extra={
                        "delivery_mode": requested_mode,
                        "characters": size["characters"],
                        "approx_tokens": size["approx_tokens"],
                        "budget_tokens": context_budget_tokens,
                        "token_count_is_estimate": True,
                    },
                )
            delivery_mode = DEFAULT_MODE
            fallback = {
                "type": "CONTEXT_MODE_FALLBACK",
                "details": {
                    "service_level": True,
                    "requested_delivery_mode": requested_mode,
                    "delivery_mode": delivery_mode,
                    "approx_tokens": size["approx_tokens"],
                    "budget_tokens": context_budget_tokens,
                },
            }
    kek_id, wrapped, dek = ctx.keyring.new_data_key()
    run = SurveyRun(
        id=uuid.uuid4(),
        organisation_id=ctx.organisation_id,
        run_kind=kind,
        case_id=case_id,
        assignment_id=assignment_id,
        attempt_id=None,
        survey_version_id=survey_version.id,
        program_version_id=program_version.id,
        snapshot_id=stored.id,
        snapshot_hash=stored.snapshot_hash,
        configuration_hash=configuration_hash,
        channel="TEXT_SIMULATION",
        requested_delivery_mode=requested_mode,
        delivery_mode=delivery_mode,
        status="IN_PROGRESS",
        conversation_disposition="NOT_STARTED",
        verification_status="NOT_EVALUATED",
        evidence_status="NOT_REQUIRED",
        mandatory_declined_count=0,
        unresolved_count=0,
        state_version=0,
        event_seq=0,
        version_unavailable_during_run=False,
        is_synthetic=True,
        test_only=bool(stored.test_only),
        state_document={},
        protected_document=b"",
        kek_id=kek_id,
        wrapped_dek=wrapped,
        aad_version=AAD_VERSION,
        client_request_id=client_request_id,
        request_hash=request_hash,
        started_at=ctx.now,
        expires_at=ctx.now + IDLE_LIMIT,
        created_by=ctx.actor_ref,
        created_at=ctx.now,
        updated_at=ctx.now,
    )
    loaded = Loaded(run, engine, out.state, out.values, variables, dek, out.directive)
    _project(run, engine, out.state)
    first: dict[str, Any] = {"values": out.values}
    if kind == "PLAYGROUND":  # a case run reads the case's own encrypted context; no copy
        first["variables"] = variables
    run.protected_document = _seal(run, dek, "run", first)
    ctx.session.add(run)
    await ctx.session.flush()
    head = out.events.pop(0)  # RUN_STARTED heads the operation
    if fallback is not None:
        out.events.insert(0, fallback)
    await _persist(ctx, loaded, out, head=head, actor_kind="SYSTEM", deliver="SESSION_START")
    await ctx.writer.append(
        ctx.session,
        AuditEntry(
            action="conversation.run.started",
            outcome="SUCCEEDED",
            actor_type=ctx.actor_type,
            actor_ref=ctx.actor_ref,
            entity_type="survey_run",
            entity_ref=str(run.id),
            details={
                "run_id": str(run.id),
                "run_kind": kind,
                "case_id": str(case_id) if case_id else None,
                "survey_version_id": str(survey_version.id),
                "program_version_id": str(program_version.id),
                "snapshot_hash": stored.snapshot_hash,
                "delivery_mode": delivery_mode,
                "requested_delivery_mode": requested_mode,
            },
        ),
    )
    return loaded


async def start_test_run(
    ctx: RunContext,
    survey_version_id: uuid.UUID,
    program_version_id: uuid.UUID,
    variables: Any,
    *,
    delivery_mode: str = DEFAULT_MODE,
    client_request_id: uuid.UUID | None = None,
    context_budget_tokens: int | None = None,
    fallback_to_step_by_step: bool = False,
) -> tuple[Loaded, bool]:
    """A synthetic test run of exactly this survey version (never "the live one"). Isolated: no
    case, no attempt, no case event. Returns (run, created); a repeated start request with the
    same request id returns the run already created."""
    if delivery_mode not in MODES:
        raise ProblemError(
            422, "VALIDATION_FAILED", errors=[{"pointer": "/delivery_mode", "code": "enum"}]
        )
    request_hash = ctx.keyring.fingerprint(
        {
            "survey_version_id": str(survey_version_id),
            "program_version_id": str(program_version_id),
            "variables": variables,
            "delivery_mode": delivery_mode,
            "context_budget_tokens": context_budget_tokens,
            "fallback_to_step_by_step": fallback_to_step_by_step,
        }
    )
    if client_request_id is not None:
        existing = (
            await ctx.session.execute(
                select(SurveyRun).where(
                    SurveyRun.created_by == ctx.actor_ref,
                    SurveyRun.client_request_id == client_request_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing.request_hash != request_hash:
                raise ProblemError(409, "IDEMPOTENCY_CONFLICT")
            return await load(ctx, existing.id), False
    survey_version = await ctx.session.get(SurveyVersion, survey_version_id)
    program_version = await ctx.session.get(ProgramVersion, program_version_id)
    if survey_version is None or program_version is None:
        raise ProblemError(404, "NOT_FOUND")
    errors = validate_variables(program_version.input_schema, variables)
    if errors:
        raise ProblemError(422, "VALIDATION_FAILED", errors=errors)
    loaded = await _create_run(
        ctx,
        kind="PLAYGROUND",
        survey_version=survey_version,
        program_version=program_version,
        variables=variables,
        delivery_mode=delivery_mode,
        client_request_id=client_request_id,
        request_hash=request_hash,
        context_budget_tokens=context_budget_tokens,
        fallback_to_step_by_step=fallback_to_step_by_step,
    )
    return loaded, True


async def start_case_run(ctx: RunContext, case_id: uuid.UUID) -> Loaded:
    """Start an operational run for a case under its pinned assignment. **The hold and
    withdrawal gate is checked in this transaction, with the survey version row locked**, so a
    hold placed at the same moment either precedes the start (refused) or follows it. A
    superseded version that the case is pinned to remains valid. Built and tested in CP-04
    Milestone 1; wired to real attempts in CP-05 and CP-08."""
    case = await cases.lock_case(ctx.session, ctx.organisation_id, case_id)
    if case is None:
        raise ProblemError(404, "NOT_FOUND")
    current = await cases.current_assignment(ctx.session, case_id)
    if current is None:
        raise ProblemError(409, "SURVEY_VERSION_UNAVAILABLE", detail="ASSIGNMENT_UNRESOLVED")
    survey_version = (
        await ctx.session.execute(
            select(SurveyVersion)
            .where(SurveyVersion.id == current.survey_version_id)
            .with_for_update()
        )
    ).scalar_one()
    allowed, _reason = assignment.may_start_call(
        await lifecycle.availability(ctx.session, survey_version)
    )
    if not allowed:
        raise ProblemError(409, "SURVEY_VERSION_UNAVAILABLE")
    program_version = await ctx.session.get(ProgramVersion, current.program_version_id)
    if program_version is None:
        raise ProblemError(404, "NOT_FOUND")
    context = cases.decrypt_context(ctx.keyring, await cases.snapshot(ctx.session, case_id))
    return await _create_run(
        ctx,
        kind="ATTEMPT",
        survey_version=survey_version,
        program_version=program_version,
        variables=context.get("variables", {}),
        delivery_mode=DEFAULT_MODE,
        case_id=case_id,
        assignment_id=current.id,
        configuration_hash=current.configuration_hash,
    )


# ----------------------------------------------------------------------------- load


async def load(ctx: RunContext, run_id: uuid.UUID, *, lock: bool = False) -> Loaded:
    query = select(SurveyRun).where(
        SurveyRun.id == run_id, SurveyRun.organisation_id == ctx.organisation_id
    )
    run = (
        await ctx.session.execute(query.with_for_update() if lock else query)
    ).scalar_one_or_none()
    if run is None:
        raise ProblemError(404, "NOT_FOUND")
    if lock:
        await ctx.session.refresh(run)
    stored = await ctx.session.get(ConversationWorkflowSnapshot, run.snapshot_id)
    program_version = await ctx.session.get(ProgramVersion, run.program_version_id)
    if stored is None or program_version is None:
        raise ProblemError(404, "NOT_FOUND")
    if snapshots.snapshot_hash(stored.document) != run.snapshot_hash:
        # Never continued on a guess.
        raise engines.EngineError("the stored workflow does not match the run")
    dek = ctx.keyring.unwrap_data_key(run.kek_id, run.wrapped_dek)
    protected = _open(run, dek, "run", run.protected_document or b"")
    if run.run_kind == "PLAYGROUND":
        variables = protected["variables"]
    else:
        assert run.case_id is not None  # noqa: S101 - database constraint
        context = cases.decrypt_context(ctx.keyring, await cases.snapshot(ctx.session, run.case_id))
        variables = context.get("variables", {})
    facts = engines.facts_for(
        program_version.input_schema, program_version.program_document, variables
    )
    engine = engines.Engine(stored.document, facts)
    state = dict(run.state_document)
    return Loaded(
        run,
        engine,
        state,
        protected["values"],
        variables,
        dek,
        engine.directive(state, protected["values"]),
    )


async def _expire(ctx: RunContext, loaded: Loaded) -> None:
    """An unfinished run past its idle limit is closed as interrupted when it is next touched.
    No background worker."""
    if loaded.run.ended_at is None and ctx.now > loaded.run.expires_at:
        await _channel(ctx, loaded, "DISCONNECT", actor_kind="SYSTEM")


async def _watch_version(ctx: RunContext, loaded: Loaded) -> list[dict[str, Any]]:
    """A hold or withdrawal placed while the run is active: the synthetic run continues and is
    flagged (owner decision Q4-7; operational behaviour is decided before CP-05)."""
    run = loaded.run
    if run.version_unavailable_during_run or run.ended_at is not None:
        return []
    version = await ctx.session.get(SurveyVersion, run.survey_version_id)
    status = await lifecycle.availability(ctx.session, version)
    if status == "AVAILABLE":
        return []
    run.version_unavailable_during_run = True
    return [{"type": "VERSION_UNAVAILABLE_DETECTED", "details": {"availability": status}}]


# ----------------------------------------------------------------------------- actions


def _result(
    call_id: Any, result: str, loaded: Loaded, directive: dict[str, Any], **extra: Any
) -> dict[str, Any]:
    out: dict[str, Any] = {"call_id": str(call_id)[:128], "result": result}
    out.update({k: v for k, v in extra.items() if v})
    out["state_version"] = int(loaded.state["state_version"])
    out["turn_token"] = engines.turn_token(loaded.state)
    out["directive"] = directive
    return out


async def dispatch(ctx: RunContext, run_id: uuid.UUID, call: dict[str, Any]) -> dict[str, Any]:
    """One tool call from the agent session bound to this run. The run row is locked, so calls
    for one run are processed one at a time. The same call id with the same arguments reports
    what the first execution did, with the CURRENT directive: a replay never moves the
    conversation backwards. The same call id with different arguments is refused."""
    loaded = await load(ctx, run_id, lock=True)
    await _expire(ctx, loaded)
    engine = loaded.engine
    tool, call_id, args = str(call.get("tool")), call.get("call_id"), call.get("args")
    if tool == "get_conversation_state":
        out = engine.apply(loaded.state, loaded.values, call)
        return _result(
            call_id,
            out.result,
            loaded,
            out.directive,
            outcome=out.outcome,
            error_code=out.error_code,
            errors=out.errors,
        )
    shape_ok = not tools.check(tool, call_id, call.get("turn_token"), args)
    key = hashlib.sha256(f"{run_id}|{tool}|{call_id}".encode()).hexdigest() if shape_ok else None
    arguments_hash = (
        ctx.keyring.fingerprint({"args": args, "turn_token": call.get("turn_token")})
        if shape_ok
        else None
    )
    if key is not None:
        earlier = (
            await ctx.session.execute(
                select(SurveyRunEvent).where(
                    SurveyRunEvent.run_id == run_id, SurveyRunEvent.idempotency_key == key
                )
            )
        ).scalar_one_or_none()
        if earlier is not None:
            directive = engine.directive(loaded.state, loaded.values)
            if earlier.arguments_hash != arguments_hash:
                loaded.run.event_seq += 1
                ctx.session.add(
                    SurveyRunEvent(
                        id=uuid.uuid4(),
                        run_id=run_id,
                        seq=loaded.run.event_seq,
                        event_type="TOOL_REJECTED",
                        occurred_at=ctx.now,
                        actor_kind="AGENT",
                        state_version_after=loaded.run.state_version,
                        tool_name=tool,
                        call_id=str(call_id),
                        result="REJECTED",
                        result_code="CALL_ID_CONFLICT",
                        details={"service_level": True},
                    )
                )
                await ctx.session.flush()
                return _result(
                    call_id, "REJECTED", loaded, directive, error_code="CALL_ID_CONFLICT"
                )
            replays = dict(loaded.run.state_document)
            replays["replayed_calls"] = int(replays.get("replayed_calls", 0)) + 1
            loaded.run.state_document = replays
            if earlier.result == "REJECTED":
                return _result(
                    call_id, "REJECTED", loaded, directive, error_code=earlier.result_code
                )
            return _result(call_id, "REPLAYED", loaded, directive, outcome=earlier.result_code)
    extra = await _watch_version(ctx, loaded)
    replayed = int(loaded.run.state_document.get("replayed_calls", 0))
    out = engine.apply(loaded.state, loaded.values, call)
    if replayed:
        out.state["replayed_calls"] = replayed
    head: dict[str, Any] = {
        "type": "TOOL_EXECUTED" if out.result == "ACCEPTED" else "TOOL_REJECTED",
        "tool_name": tool,
        "call_id": str(call_id)[:128] if shape_ok else None,
        "idempotency_key": key,
        "arguments_hash": arguments_hash,
        "result": out.result,
        "result_code": out.outcome if out.result == "ACCEPTED" else out.error_code,
        "details": {"state": loaded.state["position"] or ""},
        # What is needed to replay the run: the action as it was sent. Encrypted.
        "protected": {"action": {k: call.get(k) for k in ("tool", "call_id", "turn_token", "args")}}
        if shape_ok
        else None,
    }
    out.events = [*extra, *out.events]
    await _persist(ctx, loaded, out, head=head, actor_kind="AGENT")
    return _result(
        call_id,
        out.result,
        loaded,
        out.directive,
        outcome=out.outcome,
        error_code=out.error_code,
        errors=out.errors,
    )


async def _channel(
    ctx: RunContext, loaded: Loaded, event: str, *, actor_kind: str, failure_code: str | None = None
) -> engines.Outcome:
    action: dict[str, Any] = {"channel_event": event}
    if failure_code:
        action["failure_code"] = failure_code
    out = loaded.engine.apply(loaded.state, loaded.values, action)
    head = {
        "type": "CHANNEL_EVENT_RECEIVED",
        "result": out.result,
        "result_code": out.outcome if out.result == "ACCEPTED" else out.error_code,
        "details": {"event": event, **({"failure_code": failure_code} if failure_code else {})},
    }
    await _persist(ctx, loaded, out, head=head, actor_kind=actor_kind)
    return out


async def channel_event(
    ctx: RunContext, run_id: uuid.UUID, event: str, *, failure_code: str | None = None
) -> dict[str, Any]:
    """Something the channel reports (silence, time limit, disconnection) or, in a test, the
    tester ending the run. Not a tool: a model cannot claim the customer was silent."""
    loaded = await load(ctx, run_id, lock=True)
    out = await _channel(
        ctx,
        loaded,
        event,
        actor_kind="OPERATOR" if event == "END_TEST" else "CHANNEL",
        failure_code=failure_code,
    )
    return _result(
        "channel", out.result, loaded, out.directive, outcome=out.outcome, error_code=out.error_code
    )


# ----------------------------------------------------------------------------- reads


async def read(ctx: RunContext, run_id: uuid.UUID) -> Loaded:
    """The run as it is now. An expired unfinished run is closed as interrupted first."""
    loaded = await load(ctx, run_id, lock=True)
    await _expire(ctx, loaded)
    return loaded


async def summary(ctx: RunContext, run_id: uuid.UUID) -> dict[str, Any]:
    loaded = await read(ctx, run_id)
    out: dict[str, Any] = loaded.engine.summary(loaded.state, loaded.values)
    out["version_unavailable_during_run"] = loaded.run.version_unavailable_during_run
    return out


async def events(ctx: RunContext, run_id: uuid.UUID) -> list[SurveyRunEvent]:
    rows = await ctx.session.execute(
        select(SurveyRunEvent).where(SurveyRunEvent.run_id == run_id).order_by(SurveyRunEvent.seq)
    )
    return list(rows.scalars())


async def revisions(ctx: RunContext, run_id: uuid.UUID) -> list[dict[str, Any]]:
    """Every revision of every response, oldest first, with its decrypted answer document."""
    loaded = await load(ctx, run_id)
    rows = await ctx.session.execute(
        select(ResponseRevision)
        .where(ResponseRevision.run_id == run_id)
        .order_by(ResponseRevision.question_key, ResponseRevision.revision_no)
    )
    out = []
    for r in rows.scalars():
        purpose = f"revision:{r.question_key}:{r.revision_no}"
        out.append(
            {
                "id": r.id,
                "question_key": r.question_key,
                "revision_no": r.revision_no,
                "answer_status": r.answer_status,
                "applicability": r.applicability,
                "applicability_cause": r.applicability_cause,
                "evidence_status": r.evidence_status,
                "revision_reason": r.revision_reason,
                "supersedes_revision_id": r.supersedes_revision_id,
                "answer": _open(loaded.run, loaded.dek, purpose, r.answer_document)
                if r.answer_document is not None
                else None,
            }
        )
    return out


async def recorded_actions(ctx: RunContext, loaded: Loaded) -> list[dict[str, Any]]:
    """Every action recorded for the run, in order, exactly as it was sent (decrypted)."""
    out: list[dict[str, Any]] = []
    for e in await events(ctx, loaded.run.id):
        if e.event_type not in ACTION_EVENTS or e.details.get("service_level"):
            continue
        if e.event_type == "CHANNEL_EVENT_RECEIVED":
            action: dict[str, Any] = {"channel_event": e.details["event"]}
            if e.details.get("failure_code"):
                action["failure_code"] = e.details["failure_code"]
        elif e.protected_details is None:
            continue
        else:
            action = _open(loaded.run, loaded.dek, f"event:{e.seq}", e.protected_details)["action"]
        out.append(action)
    return out


async def replay(ctx: RunContext, run_id: uuid.UUID) -> tuple[dict[str, Any], dict[str, Any]]:
    """Rebuild the run from its event log alone: start again and apply every recorded action in
    order. Returns (state, values); equal to what is stored when the log is complete."""
    loaded = await load(ctx, run_id)
    out = loaded.engine.start()
    state, values = out.state, out.values
    for action in await recorded_actions(ctx, loaded):
        out = loaded.engine.apply(state, values, action)
        state, values = out.state, out.values
    return state, values


async def context(
    ctx: RunContext,
    run_id: uuid.UUID,
    *,
    mode: str | None = None,
    kind: str = "SESSION_START",
    release: bool = False,
    budget_tokens: int | None = None,
) -> dict[str, Any]:
    """The provider-safe context the backend would build NOW for this run, in any mode. Read
    only: asking for a HYBRID context of a STEP_BY_STEP run changes nothing about the run.
    Raises contexts.ContextBudgetExceededError when `budget_tokens` is too small."""
    loaded = await load(ctx, run_id)
    return contexts.build_context(
        loaded.engine,
        loaded.state,
        loaded.values,
        run_id=str(run_id),
        mode=mode or loaded.run.delivery_mode,
        kind=kind,
        release=release,
        budget_tokens=budget_tokens,
    )


async def list_runs(
    ctx: RunContext,
    *,
    created_by: str | None,
    limit: int,
    before: tuple[datetime, uuid.UUID] | None = None,
) -> list[SurveyRun]:
    """Synthetic test runs, newest first. `created_by` limits the list to one person's own."""
    query = select(SurveyRun).where(
        SurveyRun.organisation_id == ctx.organisation_id, SurveyRun.run_kind == "PLAYGROUND"
    )
    if created_by is not None:
        query = query.where(SurveyRun.created_by == created_by)
    if before is not None:
        at, last = before
        query = query.where(
            (SurveyRun.created_at < at) | ((SurveyRun.created_at == at) & (SurveyRun.id < last))
        )
    rows = await ctx.session.execute(
        query.order_by(SurveyRun.created_at.desc(), SurveyRun.id.desc()).limit(limit)
    )
    return list(rows.scalars())

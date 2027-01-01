"""Survey selection service (F005; configuration-authoring.md §6.3-§6.7, §12).

Takes over `resolve_assignment` from the configuration module. Intake, the supervisor commands,
the saved test scenarios and the simulator all go through `evaluate`, so there is one set of
rules and one explanation of them.

Decisions are stored append-only. Neither stored part holds a customer value: the summary has
rule results and the names of missing fields; the protected detail adds condition results,
configured comparison values and calculated-field codes.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.core.crypto import Keyring
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.assignment import engine, faults
from callbacksurvey.modules.assignment.models import AssignmentDecision
from callbacksurvey.modules.cases import service as cases
from callbacksurvey.modules.cases.models import CallbackCase
from callbacksurvey.modules.configuration import facts
from callbacksurvey.modules.configuration.models import (
    AssignmentRuleVersion,
    ConfigurationVersionHold,
    Program,
    ProgramVersion,
    Survey,
    SurveyVersion,
)
from callbacksurvey.modules.configuration.schema import sha256_jcs, validate_variables
from callbacksurvey.modules.configuration.service import PendingAssignment, ResolvedAssignment
from callbacksurvey.modules.surveys import service as studio
from callbacksurvey.modules.surveys.linter import Program as ContractProgram
from callbacksurvey.modules.surveys.linter import unsatisfied

log = structlog.get_logger(__name__)
NOT_PERMITTED = [{"pointer": "/survey_code", "code": "survey_not_permitted"}]


@dataclass
class Evaluation:
    """One evaluation: the trace, what it resolved to and the versions it used."""

    trace: engine.Trace
    program_version_id: uuid.UUID
    rule_version: AssignmentRuleVersion | None
    resolved: ResolvedAssignment | PendingAssignment
    expected_sections: list[dict[str, Any]] = field(default_factory=list)


async def program_version(
    session: AsyncSession, version_id: uuid.UUID
) -> tuple[ProgramVersion, Program] | None:
    row = (
        await session.execute(
            select(ProgramVersion, Program)
            .join(Program, Program.id == ProgramVersion.program_id)
            .where(ProgramVersion.id == version_id)
        )
    ).one_or_none()
    return None if row is None else (row[0], row[1])


async def live_rule_set(
    session: AsyncSession, program_version_id: uuid.UUID
) -> AssignmentRuleVersion | None:
    return (
        await session.execute(
            select(AssignmentRuleVersion).where(
                AssignmentRuleVersion.program_version_id == program_version_id,
                AssignmentRuleVersion.state == "ACTIVE",
            )
        )
    ).scalar_one_or_none()


async def _targets(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    pv: ProgramVersion,
    program: Program,
    codes: list[str],
    *,
    ignore_holds: bool = False,
) -> dict[str, engine.Target]:
    """The live version of each survey code and whether it can be used for this program version:
    not live, a placeholder without questions, on hold, unfit for the program, or available."""
    out: dict[str, engine.Target] = {}
    if not codes:
        return out
    rows = await session.execute(
        select(Survey.survey_code, SurveyVersion)
        .join(SurveyVersion, SurveyVersion.survey_id == Survey.id)
        .where(
            Survey.organisation_id == organisation_id,
            Survey.market_code == program.market_code,
            Survey.survey_code.in_(codes),
            SurveyVersion.state == "ACTIVE",
        )
    )
    live = {str(code): sv for code, sv in rows}
    held: set[uuid.UUID] = set()
    if live and not ignore_holds:
        held = set(
            (
                await session.execute(
                    select(ConfigurationVersionHold.survey_version_id).where(
                        ConfigurationVersionHold.survey_version_id.in_(
                            [v.id for v in live.values()]
                        ),
                        ConfigurationVersionHold.released_at.is_(None),
                    )
                )
            ).scalars()
        )
    contract_program = ContractProgram(pv.input_schema, pv.program_document, program.program_code)
    for code, sv in live.items():
        if sv.definition_document is None:
            status = "PLACEHOLDER"
        elif sv.id in held:
            status = "ON_HOLD"
        elif unsatisfied(sv.input_contract, contract_program):
            status = "INCOMPATIBLE"
        else:
            status = "AVAILABLE"
        out[code] = engine.Target(status, sv.id, sv.version_no, sv.content_hash, sv.title)
    return out


def _resolution(
    trace: engine.Trace,
    pv: ProgramVersion,
    rule: AssignmentRuleVersion | None,
    targets: dict[str, engine.Target],
) -> ResolvedAssignment | PendingAssignment:
    o = trace.outcome
    if o["kind"] != engine.ASSIGNED or rule is None:
        return PendingAssignment(str(o["pending_reason"] or "EVALUATION_ERROR"))
    target = targets[str(o["survey_code"])]
    assert target.version_id is not None  # noqa: S101 - an assigned outcome has a version
    return ResolvedAssignment(
        program_version_id=pv.id,
        survey_version_id=target.version_id,
        survey_code=str(o["survey_code"]),
        assignment_rule_version_id=rule.id,
        configuration_hash=sha256_jcs(
            {
                "program_version_hash": pv.content_hash,
                "survey_version_hash": target.content_hash,
                "rule_version_hash": rule.content_hash,
            }
        ),
        basis=str(o["basis"]),
    )


async def evaluate(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    program_version_id: uuid.UUID,
    variables: dict[str, Any],
    *,
    is_synthetic: bool,
    requested_survey_code: str | None = None,
    rule_version: AssignmentRuleVersion | None = None,
    simulate: bool = False,
) -> Evaluation:
    """Evaluate one customer record against a program version's rules.

    `rule_version` is given only by the simulator (any state); otherwise the live rule set of
    the program version is used. An unexpected evaluator failure never loses a real request:
    the decision is PENDING with `EVALUATION_ERROR` and the error is logged without values."""
    found = await program_version(session, program_version_id)
    if found is None:
        raise ProblemError(404, "NOT_FOUND")
    pv, program = found
    rule = rule_version or await live_rule_set(session, pv.id)
    if rule is None:
        reason = "NO_ACTIVE_RULE_SET" if requested_survey_code is None else None
        if reason is None:
            # CP-02 behaviour: a named survey with no rule set to permit it is refused.
            trace = engine.Trace(
                [],
                [],
                engine._outcome(
                    engine.REQUEST_REJECTED, "EXPLICIT_REQUEST", survey_code=requested_survey_code
                ),
            )
        else:
            trace = engine.pending(reason, "RULE_SET")
        return Evaluation(trace, pv.id, None, PendingAssignment(reason or "NO_ACTIVE_RULE_SET"))
    try:
        faults.point("evaluate")
        registry = facts.program_registry(pv.input_schema, pv.program_document)
        inputs = facts.lookup_in(
            variables,
            {
                "case:market_code": program.market_code,
                "case:program_code": program.program_code,
                "case:is_synthetic": is_synthetic,
            },
        )
        derived = facts.evaluate_derived_detail(pv.program_document, registry, inputs)
        lookup = facts.with_derived(inputs, derived)
        doc = engine.normalise(rule.rule_document)
        codes = sorted(
            set(doc["allowed_survey_codes"])
            | {str(r.get("then", {}).get("survey_code")) for r in doc["rules"]}
            | ({str(doc["default"]["survey_code"])} if doc["default"].get("survey_code") else set())
        )
        targets = await _targets(session, organisation_id, pv, program, codes)
        trace = engine.evaluate(
            rule_document=rule.rule_document,
            registry=registry,
            lookup=lookup,
            derived=derived,
            requested_survey_code=requested_survey_code,
            targets=lambda code: targets.get(code, engine.NOT_LIVE),
            simulate=simulate,
        )
        resolved = _resolution(trace, pv, rule, targets)
        sections: list[dict[str, Any]] = []
        if trace.outcome["kind"] == engine.ASSIGNED:
            sections = await studio.expected_sections(
                session,
                organisation_id,
                program.market_code,
                targets[str(trace.outcome["survey_code"])].version_id,
                ContractProgram(pv.input_schema, pv.program_document, program.program_code),
                lookup,
            )
        return Evaluation(trace, pv.id, rule, resolved, sections)
    except ProblemError:
        raise
    except Exception as exc:
        if simulate:
            raise
        log.error("assignment_evaluation_failed", error_type=type(exc).__name__)
        trace = engine.pending("EVALUATION_ERROR", "FAILURE")
        return Evaluation(trace, pv.id, rule, PendingAssignment("EVALUATION_ERROR"))


def reject_if_not_permitted(evaluation: Evaluation) -> None:
    """A named survey that is not permitted is refused; it is never replaced (FR-ASN-002)."""
    if evaluation.trace.outcome["kind"] == engine.REQUEST_REJECTED:
        raise ProblemError(422, "VALIDATION_FAILED", errors=NOT_PERMITTED)


# --- stored decisions -------------------------------------------------------------------------


async def record(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    case_id: uuid.UUID,
    trigger: str,
    evaluation: Evaluation,
    actor_type: str,
    actor_ref: str,
    reason_code: str | None,
    assignment_id: uuid.UUID | None,
    correlation_id: str,
    now: datetime,
    decision_id: uuid.UUID | None = None,
) -> AssignmentDecision:
    """Append the decision of one evaluation. The caller holds the case (new or locked)."""
    last = await session.scalar(
        select(func.max(AssignmentDecision.sequence)).where(AssignmentDecision.case_id == case_id)
    )
    o = evaluation.trace.outcome
    assigned = o["kind"] == engine.ASSIGNED and assignment_id is not None
    row = AssignmentDecision(
        id=decision_id or uuid.uuid4(),
        organisation_id=organisation_id,
        case_id=case_id,
        sequence=int(last or 0) + 1,
        trigger=trigger,
        program_version_id=evaluation.program_version_id,
        assignment_rule_version_id=evaluation.rule_version.id if evaluation.rule_version else None,
        outcome="ASSIGNED" if assigned else "PENDING",
        basis=o["basis"] if assigned else None,
        pending_reason=None if assigned else (o["pending_reason"] or "EVALUATION_ERROR"),
        reason_code=reason_code,
        survey_version_id=o["survey_version_id"] if assigned else None,
        case_assignment_id=assignment_id if assigned else None,
        actor_type=actor_type,
        actor_ref=actor_ref,
        evaluated_at=now,
        correlation_id=correlation_id,
        summary=engine.summary(evaluation.trace),
        detail=engine.detail(evaluation.trace, evaluation.expected_sections),
    )
    session.add(row)
    await session.flush()
    return row


async def decisions(
    session: AsyncSession, case_id: uuid.UUID, *, before: int | None, limit: int
) -> tuple[list[AssignmentDecision], bool]:
    q = select(AssignmentDecision).where(AssignmentDecision.case_id == case_id)
    if before is not None:
        q = q.where(AssignmentDecision.sequence < before)
    rows = list(
        (
            await session.execute(q.order_by(AssignmentDecision.sequence.desc()).limit(limit + 1))
        ).scalars()
    )
    return rows[:limit], len(rows) > limit


async def decision(
    session: AsyncSession, case_id: uuid.UUID, decision_id: uuid.UUID
) -> AssignmentDecision | None:
    return (
        await session.execute(
            select(AssignmentDecision).where(
                AssignmentDecision.id == decision_id, AssignmentDecision.case_id == case_id
            )
        )
    ).scalar_one_or_none()


async def rule_version_numbers(session: AsyncSession, ids: set[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    rows = await session.execute(
        select(AssignmentRuleVersion.id, AssignmentRuleVersion.version_no).where(
            AssignmentRuleVersion.id.in_(ids)
        )
    )
    return {r[0]: int(r[1]) for r in rows}


async def pinned_status(session: AsyncSession, case_id: uuid.UUID) -> str | None:
    """AVAILABLE, ON_HOLD or WITHDRAWN for the survey version the case is pinned to; None when
    it has no assignment. **The start-of-call check of CP-05 and CP-08 must refuse anything but
    AVAILABLE** (`SURVEY_VERSION_UNAVAILABLE`, configuration-authoring.md §12 rule 3)."""
    from callbacksurvey.modules.configuration import lifecycle

    current = await cases.current_assignment(session, case_id)
    if current is None:
        return None
    version = await session.get(SurveyVersion, current.survey_version_id)
    return await lifecycle.availability(session, version) if version is not None else None


def may_start_call(status: str | None) -> tuple[bool, str | None]:
    """The execution gate later checkpoints wire into call start. CP-03 starts no call."""
    if status is None:
        return False, "ASSIGNMENT_UNRESOLVED"
    return (True, None) if status == "AVAILABLE" else (False, "SURVEY_VERSION_UNAVAILABLE")


# --- supervisor commands (RS-2, RS-3, RS-5, RS-7) ----------------------------------------------


@dataclass
class CommandResult:
    case: CallbackCase
    decision: AssignmentDecision
    audit_action: str
    audit_details: dict[str, Any]


async def _manual_selection(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    pv: ProgramVersion,
    program: Program,
    rule: AssignmentRuleVersion | None,
    survey_code: str,
) -> Evaluation:
    """A supervisor's own choice: it must be in the live rule set's list of surveys, have a
    live version that is not on hold, and fit the case's pinned program version."""
    if rule is None:
        raise ProblemError(422, "VALIDATION_FAILED", errors=NOT_PERMITTED)
    allowed = engine.normalise(rule.rule_document)["allowed_survey_codes"]
    targets = await _targets(session, organisation_id, pv, program, [survey_code])
    target = targets.get(survey_code, engine.NOT_LIVE)
    if survey_code not in allowed or target.status != "AVAILABLE":
        raise ProblemError(422, "VALIDATION_FAILED", errors=NOT_PERMITTED)
    trace = engine.Trace(
        [],
        [],
        engine._outcome(
            engine.ASSIGNED,
            "MANUAL",
            basis="MANUAL_SELECTION",
            survey_code=survey_code,
            target=target,
        ),
    )
    return Evaluation(trace, pv.id, rule, _resolution(trace, pv, rule, targets))


async def assign(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    case_id: uuid.UUID,
    mode: str,
    survey_code: str | None,
    reason_code: str,
    expected_row_version: int | None,
    actor: cases.Actor,
    keyring: Keyring,
    correlation_id: str,
    now: datetime,
    in_scope: Callable[[CallbackCase], bool],
) -> CommandResult:
    """Assign (C3) or reassign (C4) one case, inside the caller's unit of work.

    Uses the case's pinned program version, that version's live rule set and the stored
    customer context, decrypted here for the evaluation only; no value leaves this function.
    A re-evaluation that selects no survey is a successful command with a recorded decision."""
    case = await cases.lock_case(session, organisation_id, case_id)
    if case is None or not in_scope(case):
        raise ProblemError(404, "NOT_FOUND")
    if case.status not in ("PENDING_ASSIGNMENT", "READY") or await cases.has_any_attempt(
        session, case.id
    ):
        raise ProblemError(409, "INVALID_STATE_TRANSITION")
    if expected_row_version is not None and case.row_version != expected_row_version:
        raise ProblemError(409, "VERSION_CONFLICT")
    found = await program_version(session, case.program_version_id)
    assert found is not None  # noqa: S101 - FK guarantees presence
    pv, program = found
    was_ready = case.status == "READY"
    if mode == "SELECT_SURVEY":
        if not survey_code:
            raise ProblemError(
                422, "VALIDATION_FAILED", errors=[{"pointer": "/survey_code", "code": "required"}]
            )
        evaluation = await _manual_selection(
            session, organisation_id, pv, program, await live_rule_set(session, pv.id), survey_code
        )
        trigger = "MANUAL_SELECTION"
    else:
        document = cases.decrypt_context(keyring, await cases.snapshot(session, case.id))
        variables = document.get("variables", {})
        if validate_variables(pv.input_schema, variables):
            # Cannot happen for a snapshot accepted at intake; never evaluate a damaged one.
            evaluation = Evaluation(
                engine.pending("EVALUATION_ERROR", "FAILURE"),
                pv.id,
                await live_rule_set(session, pv.id),
                PendingAssignment("EVALUATION_ERROR"),
            )
        else:
            evaluation = await evaluate(
                session, organisation_id, pv.id, variables, is_synthetic=case.is_synthetic
            )
        trigger = "REEVALUATION"
    decision_id = uuid.uuid4()
    details: dict[str, Any] = {
        "case_id": str(case.id),
        "decision_id": str(decision_id),
        "reason_code": reason_code,
        "mode": mode,
    }
    if isinstance(evaluation.resolved, ResolvedAssignment):
        row, previous = await cases.apply_assignment(
            session,
            case,
            evaluation.resolved,
            decision_id=decision_id,
            trigger=trigger,
            reason_code=reason_code,
            actor=actor,
            correlation_id=correlation_id,
            now=now,
        )
        recorded = await record(
            session,
            organisation_id=organisation_id,
            case_id=case.id,
            trigger=trigger,
            evaluation=evaluation,
            actor_type=actor.actor_type,
            actor_ref=actor.actor_ref,
            reason_code=reason_code,
            assignment_id=row.id,
            correlation_id=correlation_id,
            now=now,
            decision_id=decision_id,
        )
        details.update(
            assignment_id=str(row.id),
            survey_version_id=str(row.survey_version_id),
            assignment_rule_version_id=str(row.assignment_rule_version_id),
            basis=row.basis,
            row_version=case.row_version,
        )
        if previous is not None:
            details.update(
                supersedes_assignment_id=str(previous.id),
                previous_survey_version_id=str(previous.survey_version_id),
            )
        action = "case.reassigned" if was_ready else "case.assigned"
        return CommandResult(case, recorded, action, details)
    recorded = await record(
        session,
        organisation_id=organisation_id,
        case_id=case.id,
        trigger=trigger,
        evaluation=evaluation,
        actor_type=actor.actor_type,
        actor_ref=actor.actor_ref,
        reason_code=reason_code,
        assignment_id=None,
        correlation_id=correlation_id,
        now=now,
        decision_id=decision_id,
    )
    await cases.keep_pending(
        session,
        case,
        evaluation.resolved.reason,
        decision_id=decision_id,
        trigger=trigger,
        actor=actor,
        correlation_id=correlation_id,
        now=now,
    )
    details.update(pending_reason=evaluation.resolved.reason, row_version=case.row_version)
    return CommandResult(case, recorded, "case.assignment_reevaluated", details)


async def selectable_surveys(
    session: AsyncSession, organisation_id: uuid.UUID, program_version_id: uuid.UUID
) -> list[dict[str, Any]]:
    """Surveys a supervisor may choose for a case pinned to this program version: the live rule
    set's list, each marked usable only when it has a live version that is not on hold and
    fits the program version."""
    found = await program_version(session, program_version_id)
    rule = await live_rule_set(session, program_version_id)
    if found is None or rule is None:
        return []
    pv, program = found
    codes = engine.normalise(rule.rule_document)["allowed_survey_codes"]
    targets = await _targets(session, organisation_id, pv, program, codes)
    return [
        {
            "survey_code": code,
            "title": targets[code].title if code in targets else None,
            "selectable": code in targets and targets[code].status == "AVAILABLE",
        }
        for code in codes
    ]

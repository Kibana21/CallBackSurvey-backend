"""Intake pipeline (F002 spec "Intake processing and replay", normative order).

1. authorise the source (active, grant for the exact program+market) — before replay detection;
2. envelope already validated by the API layer (program-independent);
3. keyed fingerprint (ADR-018);
4. replay: (source, external reference) found -> compare with the original hash key id;
   identical -> original receipt, conflicting -> 409; never re-validated against newer versions;
5. new: synthetic/test-only match, ACTIVE program version schema validation, calculated
   fields and the published survey selection rules (one deterministic evaluation);
6. one unit of work: request (ON CONFLICT DO NOTHING) -> case/snapshot/assignment/events/outbox
   -> assignment decision -> audit (last). A concurrent twin that lost the insert race
   continues at step 4.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.core.crypto import Keyring
from callbacksurvey.core.db import Database
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.assignment import service as selection
from callbacksurvey.modules.audit.writer import AuditEntry, AuditWriter
from callbacksurvey.modules.cases import service as cases
from callbacksurvey.modules.configuration import service as configuration
from callbacksurvey.modules.configuration.schema import validate_variables
from callbacksurvey.modules.intake import faults
from callbacksurvey.modules.intake.models import CallbackRequest
from callbacksurvey.modules.sources.service import SourceRecord


@dataclass(frozen=True)
class Envelope:
    external_reference_id: str
    program_code: str
    market_code: str
    survey_code: str | None
    phone_number: str | None
    variables: dict[str, Any]

    def fingerprint_fields(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "program_code": self.program_code,
            "market_code": self.market_code,
            "variables": self.variables,
        }
        if self.survey_code is not None:
            out["survey_code"] = self.survey_code
        if self.phone_number is not None:
            out["phone_number"] = self.phone_number
        return out


@dataclass(frozen=True)
class Receipt:
    case_id: uuid.UUID
    external_reference_id: str
    status: str
    created_at: datetime


@dataclass(frozen=True)
class Outcome:
    http_status: int  # 201 created, 200 identical replay
    receipt: Receipt


class IntakeDeniedError(Exception):
    """Authorisation denial (403) that the API layer audits as `access.denied`."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(code)
        self.code, self.reason = code, reason


@dataclass(frozen=True)
class Caller:
    channel: str  # API | MANUAL
    actor_type: str  # SOURCE | STAFF
    actor_ref: str


def _authorise_source(source: SourceRecord, env: Envelope) -> None:
    if not source.active:
        raise IntakeDeniedError("SOURCE_INACTIVE", "source_inactive")
    if not source.has_grant(env.program_code, env.market_code):
        raise IntakeDeniedError("PROGRAM_NOT_PERMITTED", "program_not_permitted")


def _synthetic_match(source: SourceRecord, pv: configuration.ProgramVersionRecord) -> None:
    if source.is_synthetic != pv.test_only:  # D-09: trusted markers must agree
        raise IntakeDeniedError("PROGRAM_NOT_PERMITTED", "program_not_permitted")


async def _existing(
    session: AsyncSession, source_id: uuid.UUID, reference: str
) -> CallbackRequest | None:
    return (
        await session.execute(
            select(CallbackRequest).where(
                CallbackRequest.source_id == source_id,
                CallbackRequest.external_reference_id == reference,
            )
        )
    ).scalar_one_or_none()


async def _replay(
    db: Database,
    *,
    request: CallbackRequest,
    env: Envelope,
    source: SourceRecord,
    keyring: Keyring,
    caller: Caller,
    writer: AuditWriter,
) -> Outcome:
    async with db.unit_of_work() as s:
        case = await cases.case_for_request(s, request.id)
        if case is None:  # pragma: no cover - request and case are created atomically
            raise ProblemError(500, "INTERNAL_ERROR")
        pinned = await configuration.get_program_version(s, case.program_version_id)
        if pinned is not None:
            _synthetic_match(source, pinned)
        identical = (
            keyring.fingerprint(env.fingerprint_fields(), request.hash_key_id)
            == request.payload_hash
        )
        await writer.append(
            s,
            AuditEntry(
                action="intake.request_replayed" if identical else "intake.request_conflict",
                outcome="SUCCEEDED" if identical else "DENIED",
                actor_type=caller.actor_type,
                actor_ref=caller.actor_ref,
                entity_type="callback_request",
                entity_ref=str(request.id),
                details={
                    "request_id": str(request.id),
                    "case_id": str(case.id),
                    "channel": caller.channel,
                }
                if identical
                else {"request_id": str(request.id), "channel": caller.channel},
            ),
        )
        receipt = Receipt(case.id, case.external_reference_id, case.status, case.created_at)
    if not identical:
        raise ProblemError(409, "IDEMPOTENCY_CONFLICT")
    return Outcome(200, receipt)


async def submit(
    db: Database,
    *,
    organisation_id: uuid.UUID,
    source: SourceRecord,
    env: Envelope,
    caller: Caller,
    keyring: Keyring,
    writer: AuditWriter,
    correlation_id: str,
    now: datetime,
    manual: bool = False,
) -> Outcome:
    _authorise_source(source, env)
    async with db.session() as s:
        prior = await _existing(s, source.id, env.external_reference_id)
    if prior is not None:
        return await _replay(
            db, request=prior, env=env, source=source, keyring=keyring, caller=caller, writer=writer
        )

    async with db.session() as s:
        pv = await configuration.active_program_version(
            s, organisation_id, env.program_code, env.market_code
        )
        if pv is None:
            raise ProblemError(
                422,
                "VALIDATION_FAILED",
                errors=[{"pointer": "/program_code", "code": "unsupported_program"}],
            )
        _synthetic_match(source, pv)
        if manual and not pv.manual_intake_allowed:
            raise IntakeDeniedError("PROGRAM_NOT_PERMITTED", "program_not_permitted")
        errors = validate_variables(pv.input_schema, env.variables)
        if errors:
            raise ProblemError(422, "VALIDATION_FAILED", errors=errors)
        # Calculated fields and the published selection rules are evaluated here, once. A
        # replay never re-evaluates: it returns the decision already stored.
        evaluation = await selection.evaluate(
            s,
            organisation_id,
            pv.id,
            env.variables,
            is_synthetic=source.is_synthetic,
            requested_survey_code=env.survey_code,
        )
        selection.reject_if_not_permitted(evaluation)
        assignment = evaluation.resolved

    fingerprint = keyring.fingerprint(env.fingerprint_fields())
    raced = False
    async with db.unit_of_work() as s:
        request_id = uuid.uuid4()
        inserted = await s.scalar(
            insert(CallbackRequest)
            .values(
                id=request_id,
                organisation_id=organisation_id,
                source_id=source.id,
                external_reference_id=env.external_reference_id,
                payload_hash=fingerprint,
                hash_key_id=keyring.hmac_key_id,
                received_at=now,
                correlation_id=correlation_id,
            )
            .on_conflict_do_nothing(index_elements=["source_id", "external_reference_id"])
            .returning(CallbackRequest.id)
        )
        if inserted is None:
            raced = True
        else:
            faults.point("after_request")
            case = await cases.create_from_intake(
                s,
                organisation_id=organisation_id,
                request_id=request_id,
                source_id=source.id,
                source_code=source.source_code,
                is_synthetic=source.is_synthetic,
                external_reference_id=env.external_reference_id,
                pv=pv,
                variables=env.variables,
                phone_number=env.phone_number,
                assignment=assignment,
                keyring=keyring,
                actor=cases.Actor(caller.actor_type, caller.actor_ref),
                correlation_id=correlation_id,
                now=now,
                checkpoint=faults.point,
            )
            pinned = await cases.current_assignment(s, case.id)
            await selection.record(
                s,
                organisation_id=organisation_id,
                case_id=case.id,
                trigger="INTAKE",
                evaluation=evaluation,
                actor_type="SYSTEM",
                actor_ref="system:intake",
                reason_code=None,
                assignment_id=pinned.id if pinned else None,
                correlation_id=correlation_id,
                now=now,
            )
            faults.point("after_decision")
            await writer.append(
                s,
                AuditEntry(
                    action="intake.request_accepted",
                    outcome="SUCCEEDED",
                    actor_type=caller.actor_type,
                    actor_ref=caller.actor_ref,
                    entity_type="callback_case",
                    entity_ref=str(case.id),
                    details={
                        "request_id": str(request_id),
                        "case_id": str(case.id),
                        "program_code": env.program_code,
                        "market_code": env.market_code,
                        "initial_status": case.status,
                        "channel": caller.channel,
                    },
                ),
            )
            receipt = Receipt(case.id, case.external_reference_id, case.status, case.created_at)
    if raced:
        async with db.session() as s:
            prior = await _existing(s, source.id, env.external_reference_id)
        if prior is None:  # pragma: no cover - the conflicting row must be committed
            raise ProblemError(503, "DEPENDENCY_UNAVAILABLE")
        return await _replay(
            db, request=prior, env=env, source=source, keyring=keyring, caller=caller, writer=writer
        )
    return Outcome(201, receipt)

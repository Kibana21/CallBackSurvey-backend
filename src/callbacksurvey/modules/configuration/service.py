"""Configuration service (F002 spec "Synthetic configuration and assignment"; ADR-017).

CP-02 has no authoring API: versions are loaded by the synthetic seed or test fixtures through
`load_*`, which validate every JSON document before it is stored.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.configuration.models import (
    AssignmentRuleVersion,
    Program,
    ProgramVersion,
    Survey,
    SurveyVersion,
)
from callbacksurvey.modules.configuration.schema import (
    ConfigSchemaInvalidError,
    classification_map,
    sha256_jcs,
    validate_program_schema,
    validate_rule_document,
)

__all__ = ["ConfigSchemaInvalidError"]


@dataclass(frozen=True)
class ProgramVersionRecord:
    id: uuid.UUID
    program_id: uuid.UUID
    program_code: str
    market_code: str
    title: str
    version_no: int
    state: str
    test_only: bool
    manual_intake_allowed: bool
    input_schema: dict[str, Any]
    input_schema_hash: str
    content_hash: str


@dataclass(frozen=True)
class SurveyVersionRecord:
    id: uuid.UUID
    survey_code: str
    version_no: int
    state: str
    content_hash: str
    has_definition: bool

    @property
    def is_executable(self) -> bool:
        """A placeholder without an approved definition never authorises execution (AC-F003-011)."""
        return self.has_definition and self.state == "ACTIVE"


@dataclass(frozen=True)
class ResolvedAssignment:
    program_version_id: uuid.UUID
    survey_version_id: uuid.UUID
    survey_code: str
    assignment_rule_version_id: uuid.UUID
    configuration_hash: str
    basis: str  # DEFAULT_SURVEY | REQUESTED_SURVEY


@dataclass(frozen=True)
class PendingAssignment:
    reason: str  # NO_DEFAULT_SURVEY | NO_ACTIVE_SURVEY_VERSION


def _pv_record(pv: ProgramVersion, p: Program) -> ProgramVersionRecord:
    return ProgramVersionRecord(
        id=pv.id,
        program_id=p.id,
        program_code=p.program_code,
        market_code=p.market_code,
        title=p.title,
        version_no=pv.version_no,
        state=pv.state,
        test_only=pv.test_only,
        manual_intake_allowed=pv.manual_intake_allowed,
        input_schema=pv.input_schema,
        input_schema_hash=pv.input_schema_hash,
        content_hash=pv.content_hash,
    )


# --- loading (seed / fixtures) --------------------------------------------------------------


async def ensure_program(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    program_code: str,
    market_code: str,
    title: str,
) -> uuid.UUID:
    existing = (
        await session.execute(
            select(Program).where(
                Program.organisation_id == organisation_id,
                Program.program_code == program_code,
                Program.market_code == market_code,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing.id
    p = Program(
        id=uuid.uuid4(),
        organisation_id=organisation_id,
        program_code=program_code,
        market_code=market_code,
        title=title,
    )
    session.add(p)
    await session.flush()
    return p.id


async def load_program_version(
    session: AsyncSession,
    *,
    program_id: uuid.UUID,
    version_no: int,
    state: str,
    input_schema: dict[str, Any],
    test_only: bool,
    manual_intake_allowed: bool,
    specs_path: str,
    now: datetime,
) -> uuid.UUID:
    validate_program_schema(input_schema, specs_path)
    p = await session.get(Program, program_id)
    if p is None:
        raise ConfigSchemaInvalidError("unknown program")
    schema_hash = sha256_jcs(input_schema)
    content = {
        "program_code": p.program_code,
        "market_code": p.market_code,
        "version_no": version_no,
        "input_schema_hash": schema_hash,
        "test_only": test_only,
        "manual_intake_allowed": manual_intake_allowed,
    }
    pv = ProgramVersion(
        id=uuid.uuid4(),
        program_id=program_id,
        version_no=version_no,
        state=state,
        test_only=test_only,
        manual_intake_allowed=manual_intake_allowed,
        input_schema=input_schema,
        classification_map=classification_map(input_schema),
        input_schema_hash=schema_hash,
        content_hash=sha256_jcs(content),
        activated_at=now if state == "ACTIVE" else None,
    )
    session.add(pv)
    await session.flush()
    return pv.id


async def ensure_survey(
    session: AsyncSession, organisation_id: uuid.UUID, survey_code: str, market_code: str
) -> uuid.UUID:
    existing = (
        await session.execute(
            select(Survey).where(
                Survey.organisation_id == organisation_id,
                Survey.survey_code == survey_code,
                Survey.market_code == market_code,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing.id
    s = Survey(
        id=uuid.uuid4(),
        organisation_id=organisation_id,
        survey_code=survey_code,
        market_code=market_code,
    )
    session.add(s)
    await session.flush()
    return s.id


async def load_survey_placeholder(
    session: AsyncSession,
    *,
    survey_id: uuid.UUID,
    version_no: int,
    state: str,
    title: str,
    now: datetime,
) -> uuid.UUID:
    """CP-02 survey versions are placeholders without a definition (non-executable)."""
    s = await session.get(Survey, survey_id)
    if s is None:
        raise ConfigSchemaInvalidError("unknown survey")
    sv = SurveyVersion(
        id=uuid.uuid4(),
        survey_id=survey_id,
        version_no=version_no,
        state=state,
        title=title,
        content_hash=sha256_jcs(
            {
                "survey_code": s.survey_code,
                "market_code": s.market_code,
                "version_no": version_no,
                "title": title,
                "definition_hash": None,
            }
        ),
        definition_document=None,
        definition_hash=None,
        activated_at=now if state == "ACTIVE" else None,
    )
    session.add(sv)
    await session.flush()
    return sv.id


async def load_rule_version(
    session: AsyncSession,
    *,
    program_version_id: uuid.UUID,
    version_no: int,
    state: str,
    rule_document: dict[str, Any],
    specs_path: str,
    now: datetime,
    rule_schema_version: int = 1,
) -> uuid.UUID:
    validate_rule_document(rule_document, rule_schema_version, specs_path)
    rv = AssignmentRuleVersion(
        id=uuid.uuid4(),
        program_version_id=program_version_id,
        version_no=version_no,
        state=state,
        rule_schema_version=rule_schema_version,
        rule_document=rule_document,
        content_hash=sha256_jcs(
            {"rule_schema_version": rule_schema_version, "rule_document": rule_document}
        ),
        activated_at=now if state == "ACTIVE" else None,
    )
    session.add(rv)
    await session.flush()
    return rv.id


async def activate_program_version(
    session: AsyncSession, version_id: uuid.UUID, now: datetime
) -> None:
    """APPROVED -> ACTIVE with atomic supersession of the current ACTIVE version (§7)."""
    pv = (
        await session.execute(
            select(ProgramVersion).where(ProgramVersion.id == version_id).with_for_update()
        )
    ).scalar_one()
    current = (
        await session.execute(
            select(ProgramVersion)
            .where(ProgramVersion.program_id == pv.program_id, ProgramVersion.state == "ACTIVE")
            .with_for_update()
        )
    ).scalar_one_or_none()
    if current is not None:
        current.state, current.superseded_at = "SUPERSEDED", now
        await session.flush()
    pv.state, pv.activated_at = "ACTIVE", now
    await session.flush()


# --- queries --------------------------------------------------------------------------------


async def program_markets(
    session: AsyncSession, organisation_id: uuid.UUID
) -> set[tuple[str, str]]:
    rows = await session.execute(
        select(Program.program_code, Program.market_code).where(
            Program.organisation_id == organisation_id
        )
    )
    return {(r[0], r[1]) for r in rows}


async def active_program_version(
    session: AsyncSession, organisation_id: uuid.UUID, program_code: str, market_code: str
) -> ProgramVersionRecord | None:
    row = (
        await session.execute(
            select(ProgramVersion, Program)
            .join(Program, Program.id == ProgramVersion.program_id)
            .where(
                Program.organisation_id == organisation_id,
                Program.program_code == program_code,
                Program.market_code == market_code,
                ProgramVersion.state == "ACTIVE",
            )
        )
    ).one_or_none()
    return None if row is None else _pv_record(row[0], row[1])


async def get_program_version(
    session: AsyncSession, version_id: uuid.UUID
) -> ProgramVersionRecord | None:
    row = (
        await session.execute(
            select(ProgramVersion, Program)
            .join(Program, Program.id == ProgramVersion.program_id)
            .where(ProgramVersion.id == version_id)
        )
    ).one_or_none()
    return None if row is None else _pv_record(row[0], row[1])


async def active_versions(
    session: AsyncSession, organisation_id: uuid.UUID
) -> list[ProgramVersionRecord]:
    rows = await session.execute(
        select(ProgramVersion, Program)
        .join(Program, Program.id == ProgramVersion.program_id)
        .where(Program.organisation_id == organisation_id, ProgramVersion.state == "ACTIVE")
        .order_by(Program.program_code, Program.market_code)
    )
    return [_pv_record(pv, p) for pv, p in rows]


async def get_survey_version(
    session: AsyncSession, version_id: uuid.UUID
) -> SurveyVersionRecord | None:
    row = (
        await session.execute(
            select(SurveyVersion, Survey)
            .join(Survey, Survey.id == SurveyVersion.survey_id)
            .where(SurveyVersion.id == version_id)
        )
    ).one_or_none()
    if row is None:
        return None
    sv, s = row
    return SurveyVersionRecord(
        sv.id,
        s.survey_code,
        sv.version_no,
        sv.state,
        sv.content_hash,
        sv.definition_document is not None,
    )


async def resolve_assignment(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    pv: ProgramVersionRecord,
    requested_survey_code: str | None,
) -> ResolvedAssignment | PendingAssignment:
    """F002 spec resolution rules. Raises 422 for a survey code outside the allow-list."""
    rule = (
        await session.execute(
            select(AssignmentRuleVersion).where(
                AssignmentRuleVersion.program_version_id == pv.id,
                AssignmentRuleVersion.state == "ACTIVE",
            )
        )
    ).scalar_one_or_none()
    allowed: list[str] = list(rule.rule_document["allowed_survey_codes"]) if rule else []
    if requested_survey_code is not None and requested_survey_code not in allowed:
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/survey_code", "code": "survey_not_permitted"}],
        )
    if rule is None:
        return PendingAssignment("NO_DEFAULT_SURVEY")
    target = requested_survey_code or rule.rule_document.get("default_survey_code")
    if target is None:
        return PendingAssignment("NO_DEFAULT_SURVEY")
    row = (
        await session.execute(
            select(SurveyVersion)
            .join(Survey, Survey.id == SurveyVersion.survey_id)
            .where(
                Survey.organisation_id == organisation_id,
                Survey.survey_code == target,
                Survey.market_code == pv.market_code,
                SurveyVersion.state == "ACTIVE",
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return PendingAssignment("NO_ACTIVE_SURVEY_VERSION")
    return ResolvedAssignment(
        program_version_id=pv.id,
        survey_version_id=row.id,
        survey_code=target,
        assignment_rule_version_id=rule.id,
        configuration_hash=sha256_jcs(
            {
                "program_version_hash": pv.content_hash,
                "survey_version_hash": row.content_hash,
                "rule_version_hash": rule.content_hash,
            }
        ),
        basis="REQUESTED_SURVEY" if requested_survey_code else "DEFAULT_SURVEY",
    )

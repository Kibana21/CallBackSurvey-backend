"""The internal Python interface to conversation workflows (CP-04D; owner instruction of
2 Jan 2027, "Full workflow output"; conversation-snapshot-compiler.md §8).

Import from here. Two kinds of document exist and must not be confused:

1. The CANONICAL workflow snapshot (`workflow-snapshot.v1`): the backend's own compiled form of
   one survey version for one program version. Canonical state ids, conditions, the comparison
   a verification question uses, candidate flags, evaluation context. Configuration only: it
   holds no customer value and no reference answer. It is never given to a model. Staff read it
   only with the advanced permission.

2. PROVIDER-SAFE contexts (`conversation-context.v1`): what a model may be given. States are
   named by opaque alias; content after the verification gate is withheld until the gate passes;
   conditions are in provider form or replaced by "the backend decides"; nothing about a
   comparison, a flag or the evaluation is present. Three delivery modes project the same
   snapshot: STEP_BY_STEP (the current turn), FULL_WORKFLOW (the whole permitted workflow) and
   HYBRID (both). One engine executes all three.

Typical use
-----------
    from callbacksurvey.modules.conversation import interface as conversation

    stored = await conversation.workflow_snapshot(session, organisation_id, survey_version_id,
                                                  now=clock.now())
    canonical = stored.document                      # 1. canonical JSON (advanced staff only)
    docs = conversation.workflow_documents(stored.document, program_version)
    docs["provider"]["FULL_WORKFLOW"]["before_verification"]["json"]    # 2. provider-safe
    docs["provider"]["HYBRID"]["verified"]["prompt"]                    # readable prompt
    docs["outline"]                                  # business-readable conversation flow

    # A running conversation (a synthetic test run):
    ctx = RunContext(session, organisation_id, "STAFF", actor_ref, writer, now, keyring)
    run, _created = await conversation.start_test_run(ctx, survey_version_id, program_version_id,
                                                      variables, delivery_mode="HYBRID")
    run.context                                       # the context delivered at the start
    result = await conversation.dispatch(ctx, run.run.id, tool_call)   # same in every mode
    now = await conversation.context(ctx, run.run.id, mode="FULL_WORKFLOW")   # read only

Token counts are estimates (characters / 4). No tokenizer of any model is used, no model is
called and nothing is sent anywhere.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.configuration.models import (
    Program,
    ProgramVersion,
    Survey,
    SurveyVersion,
)
from callbacksurvey.modules.conversation import engine as engines
from callbacksurvey.modules.conversation.context import (
    DEFAULT_MODE,
    MODES,
    ContextBudgetExceededError,
    build_context,
    measure,
    render_outline,
    render_outline_text,
    render_prompt,
    sample_context,
)
from callbacksurvey.modules.conversation.models import ConversationWorkflowSnapshot
from callbacksurvey.modules.conversation.service import (
    RunContext,
    channel_event,
    context,
    dispatch,
    get_or_create_snapshot,
    start_test_run,
)
from callbacksurvey.modules.conversation.snapshot import compile_workflow, snapshot_hash
from callbacksurvey.modules.surveys import linter

__all__ = [
    "DEFAULT_MODE",
    "MODES",
    "ContextBudgetExceededError",
    "RunContext",
    "build_context",
    "channel_event",
    "compile_workflow",
    "context",
    "default_program_version",
    "dispatch",
    "get_or_create_snapshot",
    "render_outline",
    "render_outline_text",
    "render_prompt",
    "sample_context",
    "sample_engine",
    "snapshot_hash",
    "start_test_run",
    "workflow_documents",
    "workflow_snapshot",
]


async def default_program_version(
    session: AsyncSession, organisation_id: uuid.UUID, survey_version: SurveyVersion
) -> ProgramVersion:
    """The program version a survey version is run with when none is named.

    A draft names the program version it is written against: the live version of that program
    is used. A published survey names none (survey selection binds surveys to programs), so it
    is the one live program version in the survey's market whose customer fields satisfy what
    the survey needs. When more than one fits, the caller must name one."""
    if survey_version.reference_program_version_id is not None:
        reference = await session.get(ProgramVersion, survey_version.reference_program_version_id)
        program = await session.get(Program, reference.program_id) if reference else None
        if reference is None or program is None or program.organisation_id != organisation_id:
            raise ProblemError(409, "SURVEY_NOT_TESTABLE")
        live = (
            await session.execute(
                select(ProgramVersion).where(
                    ProgramVersion.program_id == program.id, ProgramVersion.state == "ACTIVE"
                )
            )
        ).scalar_one_or_none()
        return live or reference
    survey = await session.get(Survey, survey_version.survey_id)
    if survey is None or survey.organisation_id != organisation_id:
        raise ProblemError(404, "NOT_FOUND")
    rows = await session.execute(
        select(ProgramVersion, Program)
        .join(Program, Program.id == ProgramVersion.program_id)
        .where(
            Program.organisation_id == organisation_id,
            Program.market_code == survey.market_code,
            ProgramVersion.state == "ACTIVE",
        )
        .order_by(Program.program_code)
    )
    fits = [
        version
        for version, program in rows
        if not linter.unsatisfied(
            survey_version.input_contract,
            linter.Program(version.input_schema, version.program_document, program.program_code),
        )
    ]
    if not fits:
        raise ProblemError(409, "SURVEY_NOT_TESTABLE")
    if len(fits) > 1:
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/program_version_id", "code": "required"}],
        )
    return fits[0]


async def workflow_snapshot(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    survey_version_id: uuid.UUID,
    program_version_id: uuid.UUID | None = None,
    *,
    now: datetime,
    specs_path: str = "",
) -> ConversationWorkflowSnapshot:
    """The stored, immutable canonical workflow of a survey version (compiled on first use).
    `.document` is the `workflow-snapshot.v1` JSON and `.snapshot_hash` its hash."""
    survey_version = await session.get(SurveyVersion, survey_version_id)
    if survey_version is None:
        raise ProblemError(404, "NOT_FOUND")
    if program_version_id is None:
        program_version = await default_program_version(session, organisation_id, survey_version)
    else:
        found = await session.get(ProgramVersion, program_version_id)
        if found is None:
            raise ProblemError(
                422,
                "VALIDATION_FAILED",
                errors=[{"pointer": "/program_version_id", "code": "unknown_version"}],
            )
        program_version = found
    return await get_or_create_snapshot(
        session, organisation_id, survey_version, program_version, now, specs_path
    )


def sample_engine(snapshot: dict[str, Any], input_schema: Any, program_document: Any) -> Any:
    """An engine for the snapshot with NO customer record: for configuration-only views."""
    return engines.Engine(snapshot, engines.facts_for(input_schema, program_document, {}))


def workflow_documents(
    snapshot: dict[str, Any], input_schema: Any, program_document: Any
) -> dict[str, Any]:
    """Every representation of one workflow, for no particular customer.

    {
      "canonical": {"snapshot_hash", "snapshot"},          # internal; never for a model
      "outline": {...}, "outline_text": "...",             # business-readable flow
      "provider": {                                         # provider-safe
        "<MODE>": {"before_verification": {"json", "prompt", "size"},
                   "verified":            {"json", "prompt", "size"}}
      }
    }
    STEP_BY_STEP has no workflow to release, so its two entries are the same document.
    """
    engine = sample_engine(snapshot, input_schema, program_document)
    outline = render_outline(snapshot)
    provider: dict[str, Any] = {}
    for mode in MODES:
        provider[mode] = {}
        for name, verified in (("before_verification", False), ("verified", True)):
            document = sample_context(engine, mode=mode, verified=verified)
            prompt = render_prompt(document)
            provider[mode][name] = {
                "json": document,
                "prompt": prompt,
                "size": {
                    "json": {
                        "characters": document["size"]["characters"],
                        "approx_tokens": document["size"]["approx_tokens"],
                    },
                    "prompt": {
                        "characters": len(prompt),
                        "approx_tokens": (len(prompt) + 3) // 4,
                    },
                    "token_count_is_estimate": True,
                },
            }
    return {
        "canonical": {
            "snapshot_hash": snapshot["integrity"]["snapshot_hash"],
            "snapshot": snapshot,
            "size": measure(snapshot),
        },
        "outline": outline,
        "outline_text": render_outline_text(outline),
        "provider": provider,
    }

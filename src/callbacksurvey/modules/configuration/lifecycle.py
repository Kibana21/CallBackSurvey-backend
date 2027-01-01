"""Configuration lifecycle service (configuration-authoring.md §2; ADR-006).

One service for every versioned artefact type: programs, assignment rule sets (version-1 rule
documents), library modules, conversation profiles and surveys. The three survey-side types
plug in through `HOOKS` (their checks, what freezing does to their content, and their publish
and retire conditions live in `modules/surveys`); every command below is shared.

Rules enforced here (and again by the database guard triggers of migration 0010):
- Submit for approval is one transaction: validate, freeze, evidence, review, two lifecycle
  events, audit. Nothing is committed when any step fails.
- A program version and its initial rule set form a release bundle and always move together.
- No author of a version (or of a bundled version) can approve it; approval is bound to the
  reviewed content hash.
- Every command writes one lifecycle event per transition and one audit row per version, in the
  command's transaction. Audit rows are appended last (chain-head lock ordering).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.core.correlation import current_correlation_id
from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.audit.writer import AuditEntry, AuditWriter
from callbacksurvey.modules.configuration import faults
from callbacksurvey.modules.configuration import validation as lint
from callbacksurvey.modules.configuration.diff import diff_documents
from callbacksurvey.modules.configuration.models import (
    CANDIDATE_STATES,
    VERSION_STATES,
    AssignmentRuleVersion,
    ConfigurationLifecycleEvent,
    ConfigurationReview,
    ConfigurationVersionAuthor,
    ConfigurationVersionHold,
    ConversationProfile,
    ConversationProfileVersion,
    Program,
    ProgramVersion,
    QuestionModule,
    QuestionModuleVersion,
    Survey,
    SurveyVersion,
)
from callbacksurvey.modules.configuration.schema import CLASS_ORDER, ordered_schema, sha256_jcs

PROGRAM = "PROGRAM"
RULE_SET = "ASSIGNMENT_RULE_SET"
MODULE = "QUESTION_MODULE"
PROFILE = "CONVERSATION_PROFILE"
SURVEY = "SURVEY"
STUDIO_TYPES = (MODULE, PROFILE, SURVEY)
# artefact type -> (version model, column that names its parent, parent model, code attribute)
TABLES: dict[str, tuple[Any, str, Any, str]] = {
    PROGRAM: (ProgramVersion, "program_id", Program, "program_code"),
    RULE_SET: (AssignmentRuleVersion, "program_version_id", Program, "program_code"),
    MODULE: (QuestionModuleVersion, "module_id", QuestionModule, "module_code"),
    PROFILE: (ConversationProfileVersion, "profile_id", ConversationProfile, "profile_code"),
    SURVEY: (SurveyVersion, "survey_id", Survey, "survey_code"),
}
HASH_VERSION = 2
MAX_DOCUMENT_BYTES = 512 * 1024  # one limit for every artefact type (owner refinement F-4)
EMPTY_INPUT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Customer fields",
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}
EMPTY_PROGRAM_DOCUMENT: dict[str, Any] = {"derived_facts": []}
# A new rule set starts in the version-2 form with external survey requests off (§6.3).
EMPTY_RULE_DOCUMENT: dict[str, Any] = {
    "allowed_survey_codes": [],
    "explicit_request": "DISABLED",
    "rules": [],
    "default": {"action": "PENDING"},
}

Version = Any  # one of the five version models in TABLES


@dataclass(frozen=True)
class Actor:
    actor_type: str
    actor_ref: str


@dataclass
class Context:
    """Everything one command needs. `audits` are appended last, in order."""

    session: AsyncSession
    organisation_id: uuid.UUID
    actor: Actor
    writer: AuditWriter
    now: datetime
    specs_path: str
    audits: list[AuditEntry] = field(default_factory=list)


@dataclass(frozen=True)
class Located:
    """A version together with the artefact and scope it belongs to."""

    artefact_type: str
    version: Version
    artefact: Any  # the program (also for a rule set), module, conversation profile or survey
    owner: ProgramVersion | None = None  # programs and rule sets: the program version concerned

    @property
    def program(self) -> Program:
        """The program of a program version or rule set."""
        assert isinstance(self.artefact, Program)  # noqa: S101 - program types only
        return self.artefact

    @property
    def program_version(self) -> ProgramVersion:
        """The version itself for a program; the owning program version for a rule set."""
        assert self.owner is not None  # noqa: S101 - program types only
        return self.owner

    @property
    def code(self) -> str:
        return str(getattr(self.artefact, TABLES[self.artefact_type][3]))

    @property
    def market_code(self) -> str:
        return str(self.artefact.market_code)

    @property
    def title(self) -> str:
        return str(self.artefact.title)

    @property
    def organisation_id(self) -> uuid.UUID:
        org: uuid.UUID = self.artefact.organisation_id
        return org

    @property
    def artefact_id(self) -> uuid.UUID:
        if self.artefact_type == RULE_SET:
            return self.program_version.id
        ident: uuid.UUID = self.artefact.id
        return ident

    @property
    def parent_id(self) -> uuid.UUID:
        """Value of the version's parent column (what versions are numbered within)."""
        ident: uuid.UUID = getattr(self.version, TABLES[self.artefact_type][1])
        return ident

    @property
    def is_bundled(self) -> bool:
        """A rule set whose program version has never been published moves only with it."""
        return self.artefact_type == RULE_SET and self.program_version.activated_at is None


@dataclass
class Hooks:
    """What a survey-side artefact type contributes to the shared lifecycle."""

    # The validation findings of a version (draft: computed; frozen: as reviewed).
    findings: Callable[[Context, Located], Awaitable[list[lint.Finding]]]
    # Turn the validated draft into its frozen form; returns evidence extras.
    freeze: Callable[[Context, Located], Awaitable[dict[str, Any]]]
    # Reasons a version cannot be made live now / cannot be retired now.
    publish_blockers: Callable[[Context, Located], Awaitable[list[str]]]
    retire_blockers: Callable[[Context, Located], Awaitable[list[str]]]
    # Content documents by name (difference view, hashing).
    documents: Callable[[Version], dict[str, Any]]
    hash_fields: Callable[[Located], dict[str, Any]]
    # Documents as the difference view compares them, when that needs a lookup.
    compared: Callable[[AsyncSession, Located], Awaitable[dict[str, Any]]] | None = None


HOOKS: dict[str, Hooks] = {}


def conflict(code: str, detail: str | None = None, **extra: Any) -> ProblemError:
    return ProblemError(409, code, detail=detail, extra=extra or None)


# --- loading --------------------------------------------------------------------------------


async def locate(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    artefact_type: str,
    version_id: uuid.UUID,
    *,
    lock: bool = False,
) -> Located | None:
    """Load a version. With `lock`, the program row is locked first: every lifecycle command of
    one program is serialised, so state checks and the unique indexes cannot race."""
    if artefact_type in STUDIO_TYPES:
        model, parent_col, parent_model, _code = TABLES[artefact_type]
        version = await session.get(model, version_id)
        if version is None:
            return None
        stmt = select(parent_model).where(
            parent_model.id == getattr(version, parent_col),
            parent_model.organisation_id == organisation_id,
        )
        artefact = (
            await session.execute(stmt.with_for_update() if lock else stmt)
        ).scalar_one_or_none()
        if artefact is None:
            return None
        if lock:
            await session.refresh(version)
        return Located(artefact_type, version, artefact)
    if artefact_type == PROGRAM:
        pv = await session.get(ProgramVersion, version_id)
        owner = pv
    else:
        rv = await session.get(AssignmentRuleVersion, version_id)
        owner = await session.get(ProgramVersion, rv.program_version_id) if rv else None
    if owner is None:
        return None
    stmt = select(Program).where(
        Program.id == owner.program_id, Program.organisation_id == organisation_id
    )
    program = (await session.execute(stmt.with_for_update() if lock else stmt)).scalar_one_or_none()
    if program is None:
        return None
    if lock:
        await session.refresh(owner)
    if artefact_type == PROGRAM:
        return Located(PROGRAM, owner, program, owner)
    assert rv is not None  # noqa: S101 - owner is only set when the rule version exists
    if lock:
        await session.refresh(rv)
    return Located(RULE_SET, rv, program, owner)


async def _rule_sets(
    session: AsyncSession, program_version_id: uuid.UUID, states: tuple[str, ...]
) -> list[AssignmentRuleVersion]:
    rows = await session.execute(
        select(AssignmentRuleVersion)
        .where(
            AssignmentRuleVersion.program_version_id == program_version_id,
            AssignmentRuleVersion.state.in_(states),
        )
        .order_by(AssignmentRuleVersion.version_no.desc())
    )
    return list(rows.scalars())


async def bundled_rule_set(session: AsyncSession, loc: Located) -> Located | None:
    """The rule set that moves with a not-yet-published program version in its current state."""
    if loc.artefact_type != PROGRAM or loc.program_version.activated_at is not None:
        return None
    rows = await _rule_sets(session, loc.version.id, (loc.version.state,))
    return Located(RULE_SET, rows[0], loc.program, loc.program_version) if rows else None


async def _active_version(session: AsyncSession, loc: Located) -> Version | None:
    """The live version of the same artefact (for a rule set: under the live program version
    when its own program version has none yet)."""
    if loc.artefact_type in STUDIO_TYPES:
        model, parent_col, _parent, _code = TABLES[loc.artefact_type]
        return (
            await session.execute(
                select(model).where(
                    getattr(model, parent_col) == loc.parent_id, model.state == "ACTIVE"
                )
            )
        ).scalar_one_or_none()
    if loc.artefact_type == PROGRAM:
        return (
            await session.execute(
                select(ProgramVersion).where(
                    ProgramVersion.program_id == loc.program.id, ProgramVersion.state == "ACTIVE"
                )
            )
        ).scalar_one_or_none()
    own = await _rule_sets(session, loc.program_version.id, ("ACTIVE",))
    if own:
        return own[0]
    live = (
        await session.execute(
            select(ProgramVersion.id).where(
                ProgramVersion.program_id == loc.program.id, ProgramVersion.state == "ACTIVE"
            )
        )
    ).scalar_one_or_none()
    if live is None:
        return None
    rows = await _rule_sets(session, live, ("ACTIVE",))
    return rows[0] if rows else None


# --- content, hashes ------------------------------------------------------------------------


def documents(artefact_type: str, v: Version) -> dict[str, Any]:
    """Content documents by name, as the difference view and the validator see them."""
    if artefact_type in HOOKS:
        return HOOKS[artefact_type].documents(v)
    if artefact_type == PROGRAM:
        assert isinstance(v, ProgramVersion)  # noqa: S101
        return {"input_schema": v.input_schema, "program_document": v.program_document}
    assert isinstance(v, AssignmentRuleVersion)  # noqa: S101
    if v.test_scenarios:
        return {"rule_document": v.rule_document, "test_scenarios": v.test_scenarios}
    return {"rule_document": v.rule_document}


def _group_orders(schema: Any, field_order: Any) -> dict[str, list[str]]:
    """Effective order of every group: the author's list applied to the stored schema."""
    out: dict[str, list[str]] = {}

    def walk(node: Any, pointer: str) -> None:
        if not isinstance(node, dict):
            return
        if node.get("type") == "array":
            walk(node.get("items"), f"{pointer}/*")
        elif node.get("type") == "object" and isinstance(node.get("properties"), dict):
            out[pointer] = list(node["properties"])
            for key, child in node["properties"].items():
                walk(child, f"{pointer}/{key}")

    walk(ordered_schema(schema, field_order), "")
    return out


def comparable_documents(
    artefact_type: str, before: dict[str, Any] | None, after: dict[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Documents as the difference view compares them.

    The stored `field_order` list is bookkeeping: it also changes when a field is added or
    removed. What a reviewer needs to know is whether the author *re-arranged* fields, so the
    list is reported (once, as the full order of the groups concerned) only when the relative
    order of fields present in both versions differs; otherwise it is left out of both sides."""
    if artefact_type != PROGRAM:
        return before, after

    def orders(docs: dict[str, Any]) -> dict[str, list[str]]:
        return _group_orders(docs["input_schema"], docs["program_document"].get("field_order"))

    def without(docs: dict[str, Any], order: dict[str, list[str]] | None) -> dict[str, Any]:
        document = {k: v for k, v in docs["program_document"].items() if k != "field_order"}
        if order:
            document["field_order"] = order
        return {**docs, "program_document": document}

    new = orders(after)
    if before is None:
        return None, without(after, None)
    old = orders(before)
    moved = {
        group
        for group in old.keys() & new.keys()
        if [n for n in old[group] if n in new[group]] != [n for n in new[group] if n in old[group]]
    }
    return (
        without(before, {g: old[g] for g in sorted(moved)}),
        without(after, {g: new[g] for g in sorted(moved)}),
    )


async def _compared(session: AsyncSession, loc: Located, version: Version) -> dict[str, Any]:
    """The documents of `version` (a version of the same artefact as `loc`) for comparison."""
    hooks = HOOKS.get(loc.artefact_type)
    if hooks is not None and hooks.compared is not None:
        return await hooks.compared(session, Located(loc.artefact_type, version, loc.artefact))
    return documents(loc.artefact_type, version)


def content_hash(loc: Located) -> str:
    """SHA-256 over RFC 8785 of the content documents and guarded scalars (hash version 2)."""
    v = loc.version
    if loc.artefact_type in HOOKS:
        return sha256_jcs(
            {
                "hash_version": HASH_VERSION,
                "artefact_type": loc.artefact_type,
                "code": loc.code,
                "market_code": loc.market_code,
                "version_no": v.version_no,
                **HOOKS[loc.artefact_type].hash_fields(loc),
            }
        )
    if isinstance(v, ProgramVersion):
        return sha256_jcs(
            {
                "hash_version": HASH_VERSION,
                "artefact_type": PROGRAM,
                "program_code": loc.program.program_code,
                "market_code": loc.program.market_code,
                "version_no": v.version_no,
                "test_only": v.test_only,
                "manual_intake_allowed": v.manual_intake_allowed,
                "input_schema": v.input_schema,
                "program_document": v.program_document,
            }
        )
    return sha256_jcs(
        {
            "hash_version": HASH_VERSION,
            "artefact_type": RULE_SET,
            "rule_schema_version": v.rule_schema_version,
            "rule_document": v.rule_document,
            "test_scenarios": v.test_scenarios or [],
        }
    )


def tolerant_classification_map(schema: Any) -> dict[str, str]:
    """Pointer -> classification for every leaf that has a valid one (drafts may be incomplete)."""
    out: dict[str, str] = {}
    for leaf in lint.leaves(schema):
        cls = leaf.node.get("x-classification")
        if isinstance(cls, str) and cls in CLASS_ORDER:
            out[leaf.data_pointer] = cls
    return out


# --- validation -----------------------------------------------------------------------------


async def _survey_codes(
    session: AsyncSession, loc: Located
) -> tuple[frozenset[str], frozenset[str]]:
    """(codes with a live executable version, codes whose live version is a placeholder)."""
    rows = await session.execute(
        select(Survey.survey_code, SurveyVersion.definition_document.is_not(None))
        .join(SurveyVersion, SurveyVersion.survey_id == Survey.id)
        .where(
            Survey.organisation_id == loc.program.organisation_id,
            Survey.market_code == loc.program.market_code,
            SurveyVersion.state == "ACTIVE",
        )
    )
    pairs = [(r[0], bool(r[1])) for r in rows]
    return (
        frozenset(code for code, executable in pairs if executable),
        frozenset(code for code, executable in pairs if not executable),
    )


async def _survey_display(
    session: AsyncSession, loc: Located
) -> tuple[frozenset[str], dict[str, str]]:
    """(codes whose live version is on hold, title of every survey of the market in use).

    For display beside the checks and in pick-lists only: neither decides whether a rule set is
    valid. A survey whose every version was discarded or returned is left out."""
    where = (
        Survey.organisation_id == loc.program.organisation_id,
        Survey.market_code == loc.program.market_code,
    )
    titles = {
        str(code): str(title)
        for code, title in await session.execute(
            select(Survey.survey_code, Survey.title)
            .join(SurveyVersion, SurveyVersion.survey_id == Survey.id)
            .where(
                *where,
                SurveyVersion.state.in_(("DRAFT", "PENDING_APPROVAL", "APPROVED", "ACTIVE")),
            )
            .distinct()
        )
    }
    held = frozenset(
        str(code)
        for (code,) in await session.execute(
            select(Survey.survey_code)
            .join(SurveyVersion, SurveyVersion.survey_id == Survey.id)
            .join(
                ConfigurationVersionHold,
                ConfigurationVersionHold.survey_version_id == SurveyVersion.id,
            )
            .where(
                *where,
                SurveyVersion.state == "ACTIVE",
                ConfigurationVersionHold.released_at.is_(None),
            )
        )
    )
    return held, titles


async def _incompatible_surveys(session: AsyncSession, loc: Located) -> dict[str, str]:
    """Live executable surveys of the market that do not fit this rule set's program version:
    survey code -> the first customer field the program does not provide as needed (ASN-005)."""
    from callbacksurvey.modules.surveys.linter import Program as ContractProgram
    from callbacksurvey.modules.surveys.linter import unsatisfied

    pv = loc.program_version
    program = ContractProgram(pv.input_schema, pv.program_document, loc.program.program_code)
    rows = await session.execute(
        select(Survey.survey_code, SurveyVersion.input_contract)
        .join(SurveyVersion, SurveyVersion.survey_id == Survey.id)
        .where(
            Survey.organisation_id == loc.program.organisation_id,
            Survey.market_code == loc.program.market_code,
            SurveyVersion.state == "ACTIVE",
            SurveyVersion.input_contract.is_not(None),
        )
    )
    out: dict[str, str] = {}
    for code, contract in rows:
        gaps = unsatisfied(contract, program)
        if gaps:
            out[str(code)] = f"{gaps[0]['fact']}:{gaps[0]['reason']}"
    return out


async def rule_set_input(ctx: Context, loc: Located) -> lint.RuleSetInput:
    """What the rule-set checks and its test scenarios need, read once."""
    v = loc.version
    assert isinstance(v, AssignmentRuleVersion)  # noqa: S101
    executable, placeholders = await _survey_codes(ctx.session, loc)
    held, titles = await _survey_display(ctx.session, loc)
    pv = loc.program_version
    return lint.RuleSetInput(
        held_survey_codes=held,
        survey_titles=titles,
        rule_document=v.rule_document,
        rule_schema_version=v.rule_schema_version,
        executable_survey_codes=executable,
        placeholder_survey_codes=placeholders,
        incompatible=await _incompatible_surveys(ctx.session, loc),
        specs_path=ctx.specs_path,
        input_schema=pv.input_schema,
        program_document=pv.program_document,
        program_code=loc.program.program_code,
        market_code=loc.program.market_code,
        test_scenarios=v.test_scenarios,
        program_test_only=pv.test_only,
    )


async def scenario_results(ctx: Context, loc: Located) -> list[dict[str, Any]]:
    """Expected and actual result of every saved test scenario (a rule set's release evidence).
    Empty for other artefact types and for a rule set whose rules do not yet validate."""
    if loc.artefact_type != RULE_SET or not lint.looks_like_v2(loc.version.rule_document):
        return []
    data = await rule_set_input(ctx, loc)
    try:
        return lint.public_scenario_results(lint.run_scenarios(data))
    except (KeyError, TypeError, ValueError, AttributeError):
        return []  # the document is not well formed yet; its findings say so


async def findings(ctx: Context, loc: Located) -> list[lint.Finding]:
    """The one validation pipeline: used by `validate` and, authoritatively, inside Submit."""
    s = ctx.session
    if loc.artefact_type in HOOKS:
        return await HOOKS[loc.artefact_type].findings(ctx, loc)
    if loc.artefact_type == RULE_SET:
        v = loc.version
        assert isinstance(v, AssignmentRuleVersion)  # noqa: S101
        return lint.validate_rule_set(await rule_set_input(ctx, loc))
    pv = loc.version
    assert isinstance(pv, ProgramVersion)  # noqa: S101
    live = await _active_version(s, loc)
    published = live.input_schema if isinstance(live, ProgramVersion) and live.id != pv.id else None
    out = lint.validate_program(
        input_schema=pv.input_schema,
        program_document=pv.program_document,
        test_only=pv.test_only,
        published_schema=published,
        specs_path=ctx.specs_path,
    )
    if pv.activated_at is None and pv.state == "DRAFT":
        member = await bundled_rule_set(s, loc)
        if member is None:
            out.append(lint.Finding("PRG-009", "E", "program_document", "", {"reason": "missing"}))
        else:
            rule_findings = await findings(ctx, member)
            out += rule_findings
            if any(f.severity == "E" for f in rule_findings):
                out.append(
                    lint.Finding("PRG-009", "E", "program_document", "", {"reason": "invalid"})
                )
    return out


def full_report(
    loc: Located,
    items: list[lint.Finding],
    now: datetime,
    acknowledged: frozenset[tuple[str, str]] = frozenset(),
) -> dict[str, Any]:
    summary = next((dict(f.params) for f in items if f.code == "SUR-027"), None)
    return {
        "version_id": str(loc.version.id),
        "artefact_type": loc.artefact_type,
        "row_version": loc.version.row_version,
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        **lint.report(items, acknowledged),
        "path_summary": summary,
    }


async def validate(ctx: Context, loc: Located) -> dict[str, Any]:
    report = full_report(loc, await findings(ctx, loc), ctx.now)
    report["scenario_results"] = await scenario_results(ctx, loc)
    if loc.artefact_type == RULE_SET:
        report["survey_options"] = lint.survey_options(await rule_set_input(ctx, loc))
    return report


# --- bookkeeping ----------------------------------------------------------------------------


def _audit(ctx: Context, verb: str, loc: Located, **details: Any) -> None:
    v = loc.version
    frozen = v.state != "DRAFT"
    ctx.audits.append(
        AuditEntry(
            action=f"config.version.{verb}",
            outcome="SUCCEEDED",
            actor_type=ctx.actor.actor_type,
            actor_ref=ctx.actor.actor_ref,
            entity_type="configuration_version",
            entity_ref=str(v.id),
            details={
                "artefact_type": loc.artefact_type,
                "code": loc.code,
                "market_code": loc.market_code,
                "version_id": str(v.id),
                "version_no": v.version_no,
                "row_version": v.row_version,
                "content_hash": v.content_hash if frozen or verb == "saved" else None,
                **{k: (str(x) if isinstance(x, uuid.UUID) else x) for k, x in details.items()},
            },
        )
    )


async def finish(ctx: Context) -> None:
    """Append the command's audit rows as the last statements of the unit of work."""
    await ctx.session.flush()
    for entry in ctx.audits:
        await ctx.writer.append(ctx.session, entry)
    ctx.audits.clear()


async def _move(
    ctx: Context,
    loc: Located,
    to_state: str,
    command: str,
    *,
    comment: str | None = None,
    reason_code: str | None = None,
) -> None:
    v = loc.version
    from_state = v.state
    v.state = to_state
    v.row_version += 1
    v.updated_at, v.updated_by = ctx.now, ctx.actor.actor_ref
    await ctx.session.flush()
    await _event(ctx, loc, from_state, to_state, command, comment, reason_code)


async def _event(
    ctx: Context,
    loc: Located,
    from_state: str | None,
    to_state: str,
    command: str,
    comment: str | None = None,
    reason_code: str | None = None,
) -> None:
    v = loc.version
    ctx.session.add(
        ConfigurationLifecycleEvent(
            id=uuid.uuid4(),
            organisation_id=ctx.organisation_id,
            artefact_type=loc.artefact_type,
            artefact_id=loc.artefact_id,
            version_id=v.id,
            version_no=v.version_no,
            from_state=from_state,
            to_state=to_state,
            command=command,
            actor_type=ctx.actor.actor_type,
            actor_ref=ctx.actor.actor_ref,
            occurred_at=ctx.now,
            correlation_id=current_correlation_id(),
            content_hash=v.content_hash if to_state != "DRAFT" else None,
            comment=comment,
            reason_code=reason_code,
        )
    )
    await ctx.session.flush()


async def _add_author(ctx: Context, loc: Located) -> None:
    key = (loc.artefact_type, loc.version.id, ctx.actor.actor_ref)
    row = await ctx.session.get(ConfigurationVersionAuthor, key)
    if row is None:
        ctx.session.add(
            ConfigurationVersionAuthor(
                artefact_type=key[0],
                version_id=key[1],
                actor_ref=key[2],
                first_saved_at=ctx.now,
                last_saved_at=ctx.now,
            )
        )
    else:
        row.last_saved_at = ctx.now
    await ctx.session.flush()


async def authors(session: AsyncSession, artefact_type: str, version_id: uuid.UUID) -> list[str]:
    rows = await session.execute(
        select(ConfigurationVersionAuthor.actor_ref)
        .where(
            ConfigurationVersionAuthor.artefact_type == artefact_type,
            ConfigurationVersionAuthor.version_id == version_id,
        )
        .order_by(ConfigurationVersionAuthor.first_saved_at, ConfigurationVersionAuthor.actor_ref)
    )
    return [r[0] for r in rows]


async def latest_review(
    session: AsyncSession, artefact_type: str, version_id: uuid.UUID, *, open_only: bool = False
) -> ConfigurationReview | None:
    stmt = select(ConfigurationReview).where(
        ConfigurationReview.artefact_type == artefact_type,
        ConfigurationReview.version_id == version_id,
    )
    if open_only:
        stmt = stmt.where(ConfigurationReview.decision.is_(None))
    return (
        await session.execute(stmt.order_by(ConfigurationReview.submitted_at.desc()).limit(1))
    ).scalar_one_or_none()


def _expect(loc: Located, expected_row_version: int, *states: str) -> None:
    if loc.version.row_version != expected_row_version:
        raise conflict("VERSION_CONFLICT")
    if loc.version.state not in states:
        raise conflict("INVALID_STATE_TRANSITION")


async def _locked(
    ctx: Context, artefact_type: str, version_id: uuid.UUID, *, standalone: bool = True
) -> Located:
    loc = await locate(ctx.session, ctx.organisation_id, artefact_type, version_id, lock=True)
    if loc is None:
        raise ProblemError(404, "NOT_FOUND")
    if standalone and loc.is_bundled:
        # Bundled rule sets move only through the program-version operation (contract).
        raise conflict("INVALID_STATE_TRANSITION")
    return loc


async def bundle_of(ctx: Context, loc: Located) -> list[Located]:
    member = await bundled_rule_set(ctx.session, loc)
    return [loc, member] if member else [loc]


# --- L1 create, L2 save ---------------------------------------------------------------------


async def _next_version_no(session: AsyncSession, loc_type: str, parent_id: uuid.UUID) -> int:
    model, parent_col = TABLES[loc_type][0], TABLES[loc_type][1]
    rows = await session.execute(
        select(model.version_no).where(getattr(model, parent_col) == parent_id)
    )
    return max([r[0] for r in rows], default=0) + 1


async def _has_state(
    session: AsyncSession, loc_type: str, parent_id: uuid.UUID, states: tuple[str, ...]
) -> bool:
    model, parent_col = TABLES[loc_type][0], TABLES[loc_type][1]
    row = await session.execute(
        select(model.id)
        .where(getattr(model, parent_col) == parent_id, model.state.in_(states))
        .limit(1)
    )
    return row.first() is not None


async def _new_rule_draft(
    ctx: Context,
    program: Program,
    pv: ProgramVersion,
    document: dict[str, Any],
    based_on: uuid.UUID | None,
    scenarios: list[dict[str, Any]] | None = None,
) -> Located:
    rv = AssignmentRuleVersion(
        id=uuid.uuid4(),
        program_version_id=pv.id,
        version_no=await _next_version_no(ctx.session, RULE_SET, pv.id),
        state="DRAFT",
        rule_schema_version=2 if lint.looks_like_v2(document) else 1,
        rule_document=document,
        test_scenarios=list(scenarios or []),
        content_hash=sha256_jcs({"draft": True}),
        based_on_version_id=based_on,
        created_at=ctx.now,
        created_by=ctx.actor.actor_ref,
        updated_at=ctx.now,
        updated_by=ctx.actor.actor_ref,
        hash_version=HASH_VERSION,
        row_version=0,
    )
    ctx.session.add(rv)
    await ctx.session.flush()
    loc = Located(RULE_SET, rv, program, pv)
    rv.content_hash = content_hash(loc)
    await _add_author(ctx, loc)
    await _event(ctx, loc, None, "DRAFT", "CREATE")
    _audit(ctx, "created", loc, to_state="DRAFT", based_on_version_id=based_on)
    return loc


async def _new_program_draft(
    ctx: Context,
    program: Program,
    *,
    input_schema: dict[str, Any],
    program_document: dict[str, Any],
    manual_intake_allowed: bool,
    based_on: uuid.UUID | None,
) -> Located:
    pv = ProgramVersion(
        id=uuid.uuid4(),
        program_id=program.id,
        version_no=await _next_version_no(ctx.session, PROGRAM, program.id),
        state="DRAFT",
        test_only=True,  # read-only in CP-03 (configuration-authoring.md §7.5)
        manual_intake_allowed=manual_intake_allowed,
        input_schema=input_schema,
        classification_map=tolerant_classification_map(input_schema),
        program_document=program_document,
        input_schema_hash=sha256_jcs(input_schema),
        content_hash=sha256_jcs({"draft": True}),
        based_on_version_id=based_on,
        created_at=ctx.now,
        created_by=ctx.actor.actor_ref,
        updated_at=ctx.now,
        updated_by=ctx.actor.actor_ref,
        hash_version=HASH_VERSION,
        row_version=0,
    )
    ctx.session.add(pv)
    await ctx.session.flush()
    loc = Located(PROGRAM, pv, program, pv)
    pv.content_hash = content_hash(loc)
    await _add_author(ctx, loc)
    await _event(ctx, loc, None, "DRAFT", "CREATE")
    _audit(ctx, "created", loc, to_state="DRAFT", based_on_version_id=based_on)
    return loc


async def create_program(ctx: Context, program_code: str, market_code: str, title: str) -> Program:
    """New program with draft version 1 and an empty draft rule set (its release bundle)."""
    s = ctx.session
    exists = await s.scalar(
        select(Program.id).where(
            Program.organisation_id == ctx.organisation_id,
            Program.program_code == program_code,
            Program.market_code == market_code,
        )
    )
    if exists is not None:
        raise conflict("CONFLICT")
    program = Program(
        id=uuid.uuid4(),
        organisation_id=ctx.organisation_id,
        program_code=program_code,
        market_code=market_code,
        title=title,
        created_at=ctx.now,
    )
    s.add(program)
    await s.flush()
    loc = await _new_program_draft(
        ctx,
        program,
        input_schema=dict(EMPTY_INPUT_SCHEMA),
        program_document=dict(EMPTY_PROGRAM_DOCUMENT),
        manual_intake_allowed=False,
        based_on=None,
    )
    assert isinstance(loc.version, ProgramVersion)  # noqa: S101
    await _new_rule_draft(ctx, program, loc.version, dict(EMPTY_RULE_DOCUMENT), None)
    ctx.audits.insert(
        0,
        AuditEntry(
            action="config.artefact.created",
            outcome="SUCCEEDED",
            actor_type=ctx.actor.actor_type,
            actor_ref=ctx.actor.actor_ref,
            entity_type="program",
            entity_ref=str(program.id),
            details={
                "artefact_type": PROGRAM,
                "artefact_id": str(program.id),
                "code": program_code,
                "market_code": market_code,
            },
        ),
    )
    await finish(ctx)
    return program


async def create_program_draft(
    ctx: Context, program_id: uuid.UUID, based_on: Located | None, carry_forward_rules: bool
) -> Located:
    s = ctx.session
    program = (
        await s.execute(
            select(Program)
            .where(Program.id == program_id, Program.organisation_id == ctx.organisation_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if program is None:
        raise ProblemError(404, "NOT_FOUND")
    if await _has_state(s, PROGRAM, program.id, ("DRAFT",)):
        raise conflict("DRAFT_EXISTS")
    source = based_on.version if based_on else None
    assert source is None or isinstance(source, ProgramVersion)  # noqa: S101
    loc = await _new_program_draft(
        ctx,
        program,
        input_schema=dict(source.input_schema) if source else dict(EMPTY_INPUT_SCHEMA),
        program_document=dict(source.program_document) if source else dict(EMPTY_PROGRAM_DOCUMENT),
        manual_intake_allowed=source.manual_intake_allowed if source else False,
        based_on=source.id if source else None,
    )
    if carry_forward_rules:
        # The live rule document of the source version; for a version that never went live
        # (returned, cancelled) its own latest rule set; otherwise the live program's rules.
        rules: list[AssignmentRuleVersion] = []
        if source is not None:
            rules = await _rule_sets(s, source.id, ("ACTIVE",)) or await _rule_sets(
                s, source.id, VERSION_STATES
            )
        if not rules:
            live = await _active_version(s, loc)
            if isinstance(live, ProgramVersion):
                rules = await _rule_sets(s, live.id, ("ACTIVE",))
        if rules:
            assert isinstance(loc.version, ProgramVersion)  # noqa: S101
            await _new_rule_draft(
                ctx,
                program,
                loc.version,
                dict(rules[0].rule_document),
                rules[0].id,
                rules[0].test_scenarios,
            )
    await finish(ctx)
    return loc


async def create_rule_set_draft(
    ctx: Context, program_version_id: uuid.UUID, based_on: Located | None
) -> Located:
    owner = await locate(ctx.session, ctx.organisation_id, PROGRAM, program_version_id, lock=True)
    if owner is None:
        raise ProblemError(404, "NOT_FOUND")
    pv = owner.program_version
    # A rule set is drafted for a program draft (its bundle) or for the live program version.
    if pv.state not in ("DRAFT", "ACTIVE"):
        raise conflict("INVALID_STATE_TRANSITION")
    if await _has_state(ctx.session, RULE_SET, pv.id, ("DRAFT",)):
        raise conflict("DRAFT_EXISTS")
    source = based_on.version if based_on else None
    assert source is None or isinstance(source, AssignmentRuleVersion)  # noqa: S101
    loc = await _new_rule_draft(
        ctx,
        owner.program,
        pv,
        dict(source.rule_document) if source else dict(EMPTY_RULE_DOCUMENT),
        source.id if source else None,
        source.test_scenarios if source else None,
    )
    await finish(ctx)
    return loc


async def save_program_draft(
    ctx: Context,
    version_id: uuid.UUID,
    expected_row_version: int,
    *,
    input_schema: dict[str, Any],
    program_document: dict[str, Any],
    manual_intake_allowed: bool,
) -> Located:
    loc = await _locked(ctx, PROGRAM, version_id)
    _expect(loc, expected_row_version, "DRAFT")
    pv = loc.version
    assert isinstance(pv, ProgramVersion)  # noqa: S101
    pv.input_schema = input_schema
    pv.program_document = program_document
    pv.manual_intake_allowed = manual_intake_allowed
    pv.classification_map = tolerant_classification_map(input_schema)
    pv.input_schema_hash = sha256_jcs(input_schema)
    return await _saved(ctx, loc)


async def save_rule_set_draft(
    ctx: Context,
    version_id: uuid.UUID,
    expected_row_version: int,
    rule_document: dict[str, Any],
    test_scenarios: list[dict[str, Any]] | None = None,
) -> Located:
    loc = await _locked(ctx, RULE_SET, version_id, standalone=False)
    _expect(loc, expected_row_version, "DRAFT")
    rv = loc.version
    assert isinstance(rv, AssignmentRuleVersion)  # noqa: S101
    rv.rule_document = rule_document
    rv.rule_schema_version = 2 if lint.looks_like_v2(rule_document) else 1
    if test_scenarios is not None:
        rv.test_scenarios = test_scenarios
    return await _saved(ctx, loc)


async def _saved(ctx: Context, loc: Located) -> Located:
    v = loc.version
    v.content_hash = content_hash(loc)
    v.row_version += 1
    v.updated_at, v.updated_by = ctx.now, ctx.actor.actor_ref
    await ctx.session.flush()
    await _add_author(ctx, loc)
    _audit(ctx, "saved", loc)
    await finish(ctx)
    return loc


# --- L3+L4 submit ---------------------------------------------------------------------------


async def _evidence(
    ctx: Context,
    loc: Located,
    report: dict[str, Any],
    who: list[str],
    extras: dict[str, Any] | None = None,
) -> dict[str, Any]:
    live = await _active_version(ctx.session, loc)
    before, after = comparable_documents(
        loc.artefact_type,
        await _compared(ctx.session, loc, live) if live is not None else None,
        await _compared(ctx.session, loc, loc.version),
    )
    _entries, summary, _truncated, diff_hash = diff_documents(before, after)
    return {
        "content_hash": loc.version.content_hash,
        "validation_report": report,
        "diff_against_version_id": str(live.id) if live is not None else None,
        "diff_hash": diff_hash,
        "diff_summary": summary,
        "dependencies": (extras or {}).get("dependencies", []),
        "path_summary": (extras or {}).get("path_summary"),
        "scenario_results": await scenario_results(ctx, loc),
        "authors": who,
        "submitted_by": ctx.actor.actor_ref,
        "submitted_at": ctx.now.isoformat().replace("+00:00", "Z"),
        # Static approval of synthetic configuration only; never a production approval (§7.5).
        "test_only": True,
    }


async def submit(
    ctx: Context,
    artefact_type: str,
    version_id: uuid.UUID,
    expected_row_version: int,
    change_note: str,
    acknowledged: frozenset[tuple[str, str]],
) -> Located:
    """Submit for approval: DRAFT -> STAGING -> PENDING_APPROVAL in this one transaction."""
    s = ctx.session
    loc = await _locked(ctx, artefact_type, version_id)
    _expect(loc, expected_row_version, "DRAFT")
    members = await bundle_of(ctx, loc)
    for m in members:
        if await _has_state(s, m.artefact_type, m.artefact_id, CANDIDATE_STATES):
            raise conflict("CANDIDATE_EXISTS")
    items = await findings(ctx, loc)
    blocked = full_report(loc, items, ctx.now, acknowledged)
    if any(f.severity == "E" for f in items):
        raise conflict("VALIDATION_BLOCKED", validation_report=blocked)
    if lint.unacknowledged(items, acknowledged):
        raise conflict("WARNINGS_NOT_ACKNOWLEDGED", validation_report=blocked)
    bundle_id = uuid.uuid4() if len(members) > 1 else None
    for i, m in enumerate(members):
        v = m.version
        own = items if m is loc and len(members) == 1 else await _own_findings(ctx, m, items)
        # Freezing resolves what the version depends on and fixes its final content.
        extras = await HOOKS[m.artefact_type].freeze(ctx, m) if m.artefact_type in HOOKS else {}
        v.content_hash = content_hash(m)
        v.hash_version = HASH_VERSION
        v.frozen_at = ctx.now
        v.change_note = change_note
        if isinstance(v, ProgramVersion):
            v.classification_map = tolerant_classification_map(v.input_schema)
            v.input_schema_hash = sha256_jcs(v.input_schema)
        await _move(ctx, m, "STAGING", "FREEZE")
        faults.point("after_freeze")
        report = full_report(m, own, ctx.now, acknowledged)
        who = await authors(s, m.artefact_type, v.id)
        s.add(
            ConfigurationReview(
                id=uuid.uuid4(),
                organisation_id=ctx.organisation_id,
                artefact_type=m.artefact_type,
                version_id=v.id,
                bundle_id=bundle_id,
                market_code=m.market_code,
                content_hash=v.content_hash,
                submitted_by=ctx.actor.actor_ref,
                submitted_at=ctx.now,
                change_note=change_note,
                evidence=await _evidence(ctx, m, report, who, extras),
            )
        )
        await s.flush()
        faults.point("after_evidence")
        faults.point("after_first_event")
        await _move(ctx, m, "PENDING_APPROVAL", "SUBMIT", comment=change_note)
        review = await latest_review(s, m.artefact_type, v.id, open_only=True)
        _audit(
            ctx,
            "submitted",
            m,
            from_state="DRAFT",
            to_state="PENDING_APPROVAL",
            review_id=review.id if review else None,
            bundle_id=bundle_id,
        )
        if i < len(members) - 1:
            faults.point("after_member")
    await finish(ctx)
    return loc


async def _own_findings(
    ctx: Context, member: Located, combined: list[lint.Finding]
) -> list[lint.Finding]:
    """Split the combined bundle report: each review's evidence carries its own documents."""
    if member.artefact_type == RULE_SET:
        return [f for f in combined if f.document == "rule_document"]
    return [f for f in combined if f.document != "rule_document"]


# --- decisions ------------------------------------------------------------------------------


async def _decide_review(ctx: Context, m: Located, decision: str, comment: str | None) -> uuid.UUID:
    review = await latest_review(ctx.session, m.artefact_type, m.version.id, open_only=True)
    if review is None or not review.evidence:
        raise conflict("EVIDENCE_MISSING")
    await ctx.session.execute(
        update(ConfigurationReview)
        .where(ConfigurationReview.id == review.id)
        .values(
            decision=decision,
            decided_by=ctx.actor.actor_ref,
            decided_at=ctx.now,
            decision_comment=comment,
        )
    )
    return review.id


async def approve(
    ctx: Context,
    artefact_type: str,
    version_id: uuid.UUID,
    expected_row_version: int,
    expected_content_hash: str,
    comment: str | None,
) -> Located:
    loc = await _locked(ctx, artefact_type, version_id)
    _expect(loc, expected_row_version, "PENDING_APPROVAL")
    members = await bundle_of(ctx, loc)
    for m in members:
        if ctx.actor.actor_ref in await authors(ctx.session, m.artefact_type, m.version.id):
            raise conflict("SOD_CONFLICT")  # no author of any bundled version can approve
    if loc.version.content_hash != expected_content_hash:
        raise conflict("CONTENT_HASH_MISMATCH")
    for i, m in enumerate(members):
        review = await latest_review(ctx.session, m.artefact_type, m.version.id, open_only=True)
        if review is not None and review.content_hash != m.version.content_hash:
            raise conflict("CONTENT_HASH_MISMATCH")
        review_id = await _decide_review(ctx, m, "APPROVED", comment)
        await _move(ctx, m, "APPROVED", "APPROVE", comment=comment)
        faults.point("after_version_update")
        _audit(
            ctx,
            "approved",
            m,
            from_state="PENDING_APPROVAL",
            to_state="APPROVED",
            review_id=review_id,
        )
        if i < len(members) - 1:
            faults.point("after_member")
    faults.point("after_events")
    await finish(ctx)
    return loc


async def reject(
    ctx: Context, artefact_type: str, version_id: uuid.UUID, expected_row_version: int, comment: str
) -> Located:
    loc = await _locked(ctx, artefact_type, version_id)
    _expect(loc, expected_row_version, "PENDING_APPROVAL")
    for m in await bundle_of(ctx, loc):
        review_id = await _decide_review(ctx, m, "REJECTED", comment)
        await _move(ctx, m, "REJECTED", "REJECT", comment=comment)
        _audit(
            ctx,
            "rejected",
            m,
            from_state="PENDING_APPROVAL",
            to_state="REJECTED",
            review_id=review_id,
        )
    await finish(ctx)
    return loc


async def cancel_submission(
    ctx: Context, artefact_type: str, version_id: uuid.UUID, expected_row_version: int, comment: str
) -> Located:
    loc = await _locked(ctx, artefact_type, version_id)
    _expect(loc, expected_row_version, "STAGING", "PENDING_APPROVAL")
    for m in await bundle_of(ctx, loc):
        from_state = m.version.state
        review = await latest_review(ctx.session, m.artefact_type, m.version.id, open_only=True)
        review_id = await _decide_review(ctx, m, "CANCELLED", comment) if review else None
        await _move(ctx, m, "ARCHIVED", "CANCEL_SUBMISSION", comment=comment)
        _audit(
            ctx,
            "submission_cancelled",
            m,
            from_state=from_state,
            to_state="ARCHIVED",
            review_id=review_id,
        )
    await finish(ctx)
    return loc


async def discard(
    ctx: Context, artefact_type: str, version_id: uuid.UUID, expected_row_version: int
) -> Located:
    loc = await _locked(ctx, artefact_type, version_id)
    _expect(loc, expected_row_version, "DRAFT")
    for m in await bundle_of(ctx, loc):
        await _move(ctx, m, "ARCHIVED", "DISCARD")
        _audit(ctx, "discarded", m, from_state="DRAFT", to_state="ARCHIVED")
    await finish(ctx)
    return loc


# --- L8 publish, L10 retire -----------------------------------------------------------------


async def _supersede(ctx: Context, m: Located) -> None:
    """The current live version of the same activation scope becomes SUPERSEDED."""
    s = ctx.session
    if m.artefact_type in STUDIO_TYPES:
        model, parent_col = TABLES[m.artefact_type][0], TABLES[m.artefact_type][1]
        current: Version | None = (
            await s.execute(
                select(model)
                .where(getattr(model, parent_col) == m.parent_id, model.state == "ACTIVE")
                .with_for_update()
            )
        ).scalar_one_or_none()
    elif m.artefact_type == PROGRAM:
        current = (
            await s.execute(
                select(ProgramVersion)
                .where(ProgramVersion.program_id == m.program.id, ProgramVersion.state == "ACTIVE")
                .with_for_update()
            )
        ).scalar_one_or_none()
    else:
        rows = await _rule_sets(s, m.program_version.id, ("ACTIVE",))
        current = rows[0] if rows else None
    if current is None or current.id == m.version.id:
        return
    if m.artefact_type in STUDIO_TYPES:
        old = Located(m.artefact_type, current, m.artefact)
    else:
        owner = current if isinstance(current, ProgramVersion) else m.program_version
        old = Located(m.artefact_type, current, m.program, owner)
    current.superseded_at = ctx.now
    await _move(ctx, old, "SUPERSEDED", "SUPERSEDE")
    _audit(
        ctx,
        "superseded",
        old,
        from_state="ACTIVE",
        to_state="SUPERSEDED",
        related_version_id=m.version.id,
    )


async def _unreviewed_unavailable_surveys(
    ctx: Context, loc: Located, now: list[lint.Finding]
) -> list[str]:
    """A selectable survey that is not live may go live with a rule set only as a deliberate,
    reviewed choice: the maker acknowledged `ASN-015` for it and the checker saw it in the
    release evidence. One that stopped being live after the review (withdrawn, retired) was
    never reviewed in that state, so publishing is refused rather than accepted silently."""
    review = await latest_review(ctx.session, loc.artefact_type, loc.version.id)
    report = (review.evidence or {}).get("validation_report", {}) if review is not None else {}
    reviewed = {
        (str(f.get("code")), str(f.get("pointer")))
        for f in report.get("findings", [])
        if f.get("acknowledged")
    }
    return sorted({f.code for f in now if f.code == "ASN-015" and f.ref not in reviewed})


async def publish(
    ctx: Context, artefact_type: str, version_id: uuid.UUID, expected_row_version: int
) -> Located:
    s = ctx.session
    loc = await _locked(ctx, artefact_type, version_id)
    _expect(loc, expected_row_version, "APPROVED")
    members = await bundle_of(ctx, loc)
    blocking: list[str] = []
    # Release bundle: a rule set must go live with the program version, or already be live.
    if (
        artefact_type == PROGRAM
        and len(members) == 1
        and not await _rule_sets(s, loc.version.id, ("ACTIVE",))
    ):
        blocking.append("PRG-009")
    for m in members:
        if m.artefact_type in HOOKS:
            # Frozen content was validated at submit; what can change since is its environment.
            blocking += await HOOKS[m.artefact_type].publish_blockers(ctx, m)
        else:
            now = await findings(ctx, m)
            blocking += sorted({f.code for f in now if f.severity == "E"})
            if m.artefact_type == RULE_SET:
                blocking += await _unreviewed_unavailable_surveys(ctx, m, now)
    if blocking:
        raise conflict("PUBLISH_BLOCKED", detail=" ".join(sorted(set(blocking))))
    for i, m in enumerate(members):
        await _supersede(ctx, m)
        m.version.activated_at = ctx.now
        await _move(ctx, m, "ACTIVE", "PUBLISH")
        faults.point("after_version_update")
        _audit(ctx, "published", m, from_state="APPROVED", to_state="ACTIVE")
        if i < len(members) - 1:
            faults.point("after_member")
    faults.point("after_events")
    await finish(ctx)
    return loc


@dataclass(frozen=True)
class RetireFacts:
    """What other modules report about a version that is about to be retired."""

    source_granted: bool = False  # an active source may still submit requests for the program
    unresolved_cases: bool = False  # a case that is not closed or cancelled pins the version


def retire_blockers(loc: Located, facts: RetireFacts) -> list[str]:
    """Why a version cannot be retired now (configuration-authoring.md §2.4 "Retiring").

    Retiring never deletes or rewrites anything: the version row, its content, the cases that
    pin it and their snapshots stay exactly as they are. It is refused while something still
    operates on the version:
    - a live program version while an active source is granted the program (requests would be
      refused) or while unresolved cases are pinned to it;
    - a replaced program version while unresolved cases are still pinned to it;
    - a live rule set while its program version is live, or while unresolved cases pinned to
      that program version may still need it to be assigned or re-checked.
    An approved version that never went live has no dependants and can always be retired.
    """
    state = loc.version.state
    out: list[str] = []
    if loc.artefact_type == PROGRAM:
        if state == "ACTIVE" and facts.source_granted:
            out.append("ACTIVE_SOURCE_GRANT")
        if state in ("ACTIVE", "SUPERSEDED") and facts.unresolved_cases:
            out.append("UNRESOLVED_CASES")
    elif state == "ACTIVE":
        if loc.program_version.state == "ACTIVE":
            out.append("LIVE_PROGRAM_VERSION")
        if facts.unresolved_cases:
            out.append("UNRESOLVED_CASES")
    return out


async def retire(
    ctx: Context,
    artefact_type: str,
    version_id: uuid.UUID,
    expected_row_version: int,
    reason_code: str,
    facts: RetireFacts,
) -> Located:
    loc = await _locked(ctx, artefact_type, version_id)
    _expect(loc, expected_row_version, "APPROVED", "ACTIVE", "SUPERSEDED")
    if loc.artefact_type in HOOKS:
        blockers = (
            await HOOKS[loc.artefact_type].retire_blockers(ctx, loc)
            if loc.version.state == "ACTIVE"
            else []
        )
    else:
        blockers = retire_blockers(loc, facts)
    if blockers:
        raise conflict("IN_USE", detail=" ".join(blockers))
    for m in await bundle_of(ctx, loc):
        from_state = m.version.state
        await _move(ctx, m, "ARCHIVED", "RETIRE", reason_code=reason_code)
        _audit(
            ctx, "retired", m, from_state=from_state, to_state="ARCHIVED", reason_code=reason_code
        )
    await finish(ctx)
    return loc


# --- holding or withdrawing an incorrect published survey (§12) ------------------------------


async def open_hold(
    session: AsyncSession, version_id: uuid.UUID
) -> ConfigurationVersionHold | None:
    return (
        await session.execute(
            select(ConfigurationVersionHold).where(
                ConfigurationVersionHold.survey_version_id == version_id,
                ConfigurationVersionHold.released_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def availability(session: AsyncSession, version: Any) -> str:
    """AVAILABLE, ON_HOLD or WITHDRAWN: whether a survey version may be assigned and executed.
    This is the status the call-start check of later checkpoints must consult."""
    if version.state == "WITHDRAWN":
        return "WITHDRAWN"
    return "ON_HOLD" if await open_hold(session, version.id) is not None else "AVAILABLE"


async def place_hold(
    ctx: Context, version_id: uuid.UUID, reason_code: str, comment: str
) -> Located:
    """Attach a hold. State and content are untouched; no case is changed."""
    loc = await _locked(ctx, SURVEY, version_id)
    if loc.version.state not in ("ACTIVE", "SUPERSEDED"):
        raise conflict("INVALID_STATE_TRANSITION")
    if await open_hold(ctx.session, version_id) is not None:
        raise conflict("HOLD_EXISTS")
    ctx.session.add(
        ConfigurationVersionHold(
            id=uuid.uuid4(),
            organisation_id=ctx.organisation_id,
            survey_version_id=version_id,
            reason_code=reason_code,
            comment=comment,
            placed_by=ctx.actor.actor_ref,
            placed_at=ctx.now,
            correlation_id=current_correlation_id(),
        )
    )
    await ctx.session.flush()
    state = loc.version.state
    await _event(ctx, loc, state, state, "HOLD_PLACED", comment, reason_code)
    _audit(ctx, "hold_placed", loc, reason_code=reason_code)
    await finish(ctx)
    return loc


async def release_hold(ctx: Context, version_id: uuid.UUID, comment: str) -> Located:
    loc = await _locked(ctx, SURVEY, version_id)
    hold = await open_hold(ctx.session, version_id)
    if hold is None:
        raise conflict("NO_ACTIVE_HOLD")
    hold.released_by, hold.released_at, hold.release_comment = (
        ctx.actor.actor_ref,
        ctx.now,
        comment,
    )
    await ctx.session.flush()
    state = loc.version.state
    await _event(ctx, loc, state, state, "HOLD_RELEASED", comment, hold.reason_code)
    _audit(ctx, "hold_released", loc, reason_code=hold.reason_code)
    await finish(ctx)
    return loc


async def withdraw(
    ctx: Context, version_id: uuid.UUID, expected_row_version: int, reason_code: str, comment: str
) -> Located:
    """ACTIVE or SUPERSEDED -> WITHDRAWN. Not reversible; content unchanged; allowed even when
    rules select the survey (it then has no live version). No case is changed or reassigned."""
    loc = await _locked(ctx, SURVEY, version_id)
    _expect(loc, expected_row_version, "ACTIVE", "SUPERSEDED")
    hold = await open_hold(ctx.session, version_id)
    if hold is not None:  # the withdrawal closes any open hold
        hold.released_by, hold.released_at, hold.release_comment = (
            ctx.actor.actor_ref,
            ctx.now,
            "Closed by withdrawal",
        )
        await ctx.session.flush()
    from_state = loc.version.state
    await _move(ctx, loc, "WITHDRAWN", "WITHDRAW", comment=comment, reason_code=reason_code)
    _audit(
        ctx, "withdrawn", loc, from_state=from_state, to_state="WITHDRAWN", reason_code=reason_code
    )
    await finish(ctx)
    return loc


async def holds(session: AsyncSession, version_id: uuid.UUID) -> list[ConfigurationVersionHold]:
    rows = await session.execute(
        select(ConfigurationVersionHold)
        .where(ConfigurationVersionHold.survey_version_id == version_id)
        .order_by(ConfigurationVersionHold.placed_at.desc())
    )
    return list(rows.scalars())


# --- read models ----------------------------------------------------------------------------


async def version_refs(
    session: AsyncSession, parent_id: uuid.UUID, artefact_type: str = PROGRAM
) -> dict[str, Any]:
    """The live, draft and candidate versions of one artefact."""
    model, parent_col = TABLES[artefact_type][0], TABLES[artefact_type][1]
    rows = list(
        (
            await session.execute(
                select(model)
                .where(getattr(model, parent_col) == parent_id)
                .order_by(model.version_no.desc())
            )
        ).scalars()
    )

    def first(*states: str) -> Any:
        return next((v for v in rows if v.state in states), None)

    return {
        "active_version": first("ACTIVE"),
        "draft_version": first("DRAFT"),
        "candidate_version": first(*CANDIDATE_STATES),
    }


async def diff(session: AsyncSession, loc: Located, against: Located | None) -> dict[str, Any]:
    before, after = comparable_documents(
        loc.artefact_type,
        await _compared(session, against, against.version) if against else None,
        await _compared(session, loc, loc.version),
    )
    entries, summary, truncated, _hash = diff_documents(before, after)

    def frozen_hash(x: Located | None) -> str | None:
        return x.version.content_hash if x is not None and x.version.state != "DRAFT" else None

    return {
        "artefact_type": loc.artefact_type,
        "version_id": loc.version.id,
        "against_version_id": against.version.id if against else None,
        "content_hash": frozen_hash(loc),
        "against_content_hash": frozen_hash(against),
        "summary": summary,
        "entries": entries,
        "truncated": truncated,
    }


async def default_diff_target(session: AsyncSession, loc: Located) -> Located | None:
    """Without `against`: the live version of the artefact, else the version it was copied from."""
    live = await _active_version(session, loc)
    target_id = live.id if live is not None and live.id != loc.version.id else None
    if target_id is None:
        target_id = loc.version.based_on_version_id
    if target_id is None:
        return None
    return await locate(session, loc.organisation_id, loc.artefact_type, target_id)


# Shared building blocks for the survey-side authoring service (`modules/surveys/service.py`).
add_author = _add_author
record_event = _event
record_audit = _audit
saved = _saved
locked = _locked
expect = _expect
next_version_no = _next_version_no
has_state = _has_state
active_version = _active_version

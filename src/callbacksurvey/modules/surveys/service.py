"""Authoring service for library modules, conversation styles and surveys.

Owns what is specific to these three artefact types: creating them, saving drafts, resolving the
exact versions a survey pins, freezing a survey into its self-contained form, and the conditions
for publishing and retiring. States, approval, evidence, history and audit are the shared
lifecycle service (`modules/configuration/lifecycle.py`), into which this module registers.
"""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from typing import Any

import rfc8785
from sqlalchemy import ColumnElement, and_, delete, false, or_, select, true, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.core.errors import ProblemError
from callbacksurvey.modules.access.scope import Scope
from callbacksurvey.modules.audit.writer import AuditEntry
from callbacksurvey.modules.configuration import lifecycle
from callbacksurvey.modules.configuration import validation as lint
from callbacksurvey.modules.configuration.lifecycle import (
    MODULE,
    PROFILE,
    STUDIO_TYPES,
    SURVEY,
    TABLES,
    Context,
    Hooks,
    Located,
    conflict,
)
from callbacksurvey.modules.configuration.models import (
    AssignmentRuleVersion,
    ConversationProfile,
    ConversationProfileVersion,
    Program,
    ProgramVersion,
    QuestionModule,
    QuestionModuleVersion,
    Survey,
    SurveyModuleRef,
    SurveyVersion,
)
from callbacksurvey.modules.configuration.schema import sha256_jcs
from callbacksurvey.modules.surveys import defaults, linter, preview
from callbacksurvey.modules.surveys import graph as graphs
from callbacksurvey.modules.surveys.model import KEY, Section, as_dict, inline_section

PINNABLE = ("ACTIVE", "SUPERSEDED")
KINDS = ("OPENING", "IDENTITY", "STANDARD", "CONCLUSION")


def _f(code: str, severity: str, pointer: str, **params: str | int | bool) -> lint.Finding:
    return lint.Finding(code, severity, linter.DOC, pointer, dict(params))


# --- loading what a survey depends on -------------------------------------------------------


@dataclass
class Resolved:
    sections: list[Section] = field(default_factory=list)
    findings: list[lint.Finding] = field(default_factory=list)
    profile: dict[str, Any] | None = None
    profile_version: ConversationProfileVersion | None = None
    dependencies: list[dict[str, Any]] = field(default_factory=list)
    pins: list[tuple[int, str, uuid.UUID | None]] = field(default_factory=list)


async def _module_version(
    session: AsyncSession, organisation_id: uuid.UUID, market: str, code: Any, version_no: Any
) -> tuple[QuestionModule | None, QuestionModuleVersion | None, int | None]:
    module = (
        await session.execute(
            select(QuestionModule).where(
                QuestionModule.organisation_id == organisation_id,
                QuestionModule.market_code == market,
                QuestionModule.module_code == str(code),
            )
        )
    ).scalar_one_or_none()
    if module is None or not isinstance(version_no, int):
        return module, None, None
    rows = list(
        (
            await session.execute(
                select(QuestionModuleVersion).where(QuestionModuleVersion.module_id == module.id)
            )
        ).scalars()
    )
    live = next((v.version_no for v in rows if v.state == "ACTIVE"), None)
    return module, next((v for v in rows if v.version_no == version_no), None), live


async def _profile_version(
    session: AsyncSession, organisation_id: uuid.UUID, market: str, code: Any, version_no: Any
) -> tuple[ConversationProfile | None, ConversationProfileVersion | None, int | None]:
    profile = (
        await session.execute(
            select(ConversationProfile).where(
                ConversationProfile.organisation_id == organisation_id,
                ConversationProfile.market_code == market,
                ConversationProfile.profile_code == str(code),
            )
        )
    ).scalar_one_or_none()
    if profile is None or not isinstance(version_no, int):
        return profile, None, None
    rows = list(
        (
            await session.execute(
                select(ConversationProfileVersion).where(
                    ConversationProfileVersion.profile_id == profile.id
                )
            )
        ).scalars()
    )
    live = next((v.version_no for v in rows if v.state == "ACTIVE"), None)
    return profile, next((v for v in rows if v.version_no == version_no), None), live


def _pin(
    artefact_type: str, code: str, v: Any, alias: str | None, live: int | None
) -> dict[str, Any]:
    return {
        "artefact_type": artefact_type,
        "code": code,
        "version_id": str(v.id),
        "version_no": v.version_no,
        "state": v.state,
        "content_hash": v.content_hash,
        "alias": alias,
        "newer_version_available": live is not None and live > v.version_no,
    }


async def resolve(
    session: AsyncSession, organisation_id: uuid.UUID, market: str, document: Any, *, frozen: bool
) -> Resolved:
    """Look up every module and conversation style version the survey pins (§3.3). A frozen
    survey carries its own copies, so nothing is looked up for it."""
    out = Resolved()
    doc = document if isinstance(document, dict) else {}
    raw_sections = doc.get("sections")
    for i, raw in enumerate(raw_sections if isinstance(raw_sections, list) else []):
        if not isinstance(raw, dict):
            continue
        alias = str(raw.get("alias", ""))
        if isinstance(raw.get("inline"), dict):
            out.sections.append(inline_section(len(out.sections), raw))
            out.sections[-1].pointer = f"/sections/{i}"
            out.sections[-1].content_pointer = f"/sections/{i}/inline"
            out.pins.append((i, alias, None))
            continue
        ref = raw.get("module")
        if not isinstance(ref, dict):
            continue
        code, version_no = ref.get("module_code"), ref.get("version_no")
        definition: Any = None
        content_hash: str | None = None
        version_id: uuid.UUID | None = None
        if frozen and isinstance(raw.get("resolved"), dict):
            definition = raw["resolved"].get("definition")
            content_hash = raw["resolved"].get("content_hash")
        if not frozen:
            module, v, live = await _module_version(
                session, organisation_id, market, code, version_no
            )
            pointer = f"/sections/{i}/module"
            if module is None or v is None:
                out.findings.append(_f("SUR-003", "E", pointer, reason="not_found", name=str(code)))
            elif v.state not in PINNABLE:
                out.findings.append(
                    _f("SUR-003", "E", pointer, reason="not_published", name=str(code))
                )
            else:
                if v.state == "SUPERSEDED":
                    out.findings.append(_f("SUR-004", "W", pointer, name=str(code)))
                definition, content_hash, version_id = v.definition_document, v.content_hash, v.id
                out.dependencies.append(_pin(MODULE, module.module_code, v, alias, live))
        out.pins.append((i, alias, version_id))
        if not isinstance(definition, dict):
            continue
        overrides = raw.get("route_overrides")
        sec = Section(
            index=len(out.sections),
            alias=alias,
            definition=definition,
            pointer=f"/sections/{i}",
            content_pointer=None,
            module_code=str(code),
            version_no=version_no if isinstance(version_no, int) else None,
            module_version_id=version_id,
            content_hash=content_hash,
            extra_condition=raw.get("applicable_if"),
        )
        for j, item in enumerate(overrides if isinstance(overrides, list) else []):
            if isinstance(item, dict) and isinstance(item.get("routes"), list):
                sec.route_overrides[str(item.get("step"))] = [
                    r for r in item["routes"] if isinstance(r, dict)
                ]
                sec.route_override_pointers[str(item.get("step"))] = (
                    f"/sections/{i}/route_overrides/{j}/routes"
                )
        out.sections.append(sec)
    ref = doc.get("profile")
    if isinstance(ref, dict):
        if frozen and isinstance(ref.get("resolved"), dict):
            out.profile = ref["resolved"].get("definition")
        elif not frozen:
            profile, pv, live = await _profile_version(
                session, organisation_id, market, ref.get("profile_code"), ref.get("version_no")
            )
            code = str(ref.get("profile_code"))
            if profile is None or pv is None:
                out.findings.append(_f("SUR-003", "E", "/profile", reason="not_found", name=code))
            elif pv.state not in PINNABLE:
                out.findings.append(
                    _f("SUR-003", "E", "/profile", reason="not_published", name=code)
                )
            else:
                if pv.state == "SUPERSEDED":
                    out.findings.append(_f("SUR-004", "W", "/profile", name=code))
                out.profile, out.profile_version = pv.definition_document, pv
                out.dependencies.append(_pin(PROFILE, profile.profile_code, pv, None, live))
    return out


async def reference_program(
    session: AsyncSession, organisation_id: uuid.UUID, version_id: uuid.UUID | None
) -> linter.Program | None:
    if version_id is None:
        return None
    row = (
        await session.execute(
            select(ProgramVersion, Program)
            .join(Program, Program.id == ProgramVersion.program_id)
            .where(ProgramVersion.id == version_id, Program.organisation_id == organisation_id)
        )
    ).one_or_none()
    if row is None:
        return None
    pv, program = row
    return linter.Program(pv.input_schema, pv.program_document, program.program_code)


# --- validation -----------------------------------------------------------------------------


async def _reviewed_findings(ctx: Context, loc: Located) -> list[lint.Finding]:
    """A frozen version's findings are the ones in its release evidence (what was reviewed)."""
    review = await lifecycle.latest_review(ctx.session, loc.artefact_type, loc.version.id)
    report = (review.evidence or {}).get("validation_report", {}) if review else {}
    return [
        lint.Finding(f["code"], f["severity"], f["document"], f["pointer"], dict(f["params"]))
        for f in report.get("findings", [])
    ]


async def check_survey(ctx: Context, loc: Located) -> tuple[linter.SurveyResult, Resolved]:
    v: SurveyVersion = loc.version
    frozen = v.state != "DRAFT"
    resolved = await resolve(
        ctx.session, loc.organisation_id, loc.market_code, v.definition_document, frozen=frozen
    )
    program = await reference_program(
        ctx.session, loc.organisation_id, v.reference_program_version_id
    )
    result = linter.validate_survey(
        linter.SurveyInput(
            document=v.definition_document,
            sections=resolved.sections,
            reference_findings=resolved.findings,
            profile=resolved.profile,
            program=program,
            test_only=v.test_only,
        ),
        ctx.specs_path,
    )
    return result, resolved


async def _findings(ctx: Context, loc: Located) -> list[lint.Finding]:
    v = loc.version
    if v.state != "DRAFT":
        return await _reviewed_findings(ctx, loc)
    if loc.artefact_type == PROFILE:
        return linter.validate_profile(v.definition_document, ctx.specs_path)
    if loc.artefact_type == MODULE:
        program = await reference_program(
            ctx.session, loc.organisation_id, v.reference_program_version_id
        )
        return linter.validate_module(v.definition_document, program, ctx.specs_path)
    result, _resolved = await check_survey(ctx, loc)
    return result.findings


# --- freezing -------------------------------------------------------------------------------


async def _write_pins(session: AsyncSession, v: SurveyVersion, resolved: Resolved) -> None:
    await session.execute(delete(SurveyModuleRef).where(SurveyModuleRef.survey_version_id == v.id))
    await session.flush()
    seen: set[str] = set()
    for position, alias, module_version_id in resolved.pins:
        if not KEY.match(alias) or alias in seen:
            continue  # an incomplete draft: reported by validation, not stored as a pin
        seen.add(alias)
        session.add(
            SurveyModuleRef(
                survey_version_id=v.id,
                position=position,
                alias=alias,
                module_version_id=module_version_id,
            )
        )
    await session.flush()


async def _freeze(ctx: Context, loc: Located) -> dict[str, Any]:
    v = loc.version
    if loc.artefact_type == PROFILE:
        return {}
    if loc.artefact_type == MODULE:
        program = await reference_program(
            ctx.session, loc.organisation_id, v.reference_program_version_id
        )
        from callbacksurvey.modules.surveys.model import module_section

        v.input_contract = linter.input_contract(
            [module_section(v.definition_document)], linter.Context(program=program)
        )
        v.reference_program_version_id = None  # drafting aid only (§4.3)
        return {}
    result, resolved = await check_survey(ctx, loc)
    document = copy.deepcopy(v.definition_document)
    by_position = {s.pointer: s for s in resolved.sections}
    for i, raw in enumerate(document["sections"]):
        sec = by_position.get(f"/sections/{i}")
        if sec is not None and "module" in raw:
            raw["resolved"] = {"content_hash": sec.content_hash, "definition": sec.definition}
    assert resolved.profile_version is not None  # noqa: S101 - validation passed (SUR-003)
    document["profile"]["resolved"] = {
        "content_hash": resolved.profile_version.content_hash,
        "definition": resolved.profile,
    }
    document["input_contract"] = result.input_contract
    document["graph"] = graphs.stored(result.graph)
    await _write_pins(ctx.session, v, resolved)
    v.definition_document = document
    v.definition_hash = sha256_jcs(document)
    v.definition_schema_version = 2
    v.input_contract = result.input_contract
    v.conversation_profile_version_id = resolved.profile_version.id
    v.reference_program_version_id = None  # drafting aid only (§4.3)
    return {"dependencies": resolved.dependencies, "path_summary": result.path_summary}


# --- publish and retire conditions ----------------------------------------------------------


async def _selecting_programs(
    session: AsyncSession, loc: Located
) -> list[tuple[Program, ProgramVersion]]:
    """Live program versions whose live survey selection can choose this survey."""
    rows = await session.execute(
        select(Program, ProgramVersion, AssignmentRuleVersion.rule_document)
        .join(ProgramVersion, ProgramVersion.program_id == Program.id)
        .join(AssignmentRuleVersion, AssignmentRuleVersion.program_version_id == ProgramVersion.id)
        .where(
            Program.organisation_id == loc.organisation_id,
            Program.market_code == loc.market_code,
            ProgramVersion.state == "ACTIVE",
            AssignmentRuleVersion.state == "ACTIVE",
        )
        .order_by(Program.program_code)
    )
    out = []
    for program, pv, document in rows:
        allowed = document.get("allowed_survey_codes") if isinstance(document, dict) else None
        if isinstance(allowed, list) and loc.code in allowed:
            out.append((program, pv))
    return out


async def _publish_blockers(ctx: Context, loc: Located) -> list[str]:
    if loc.artefact_type != SURVEY:
        return []
    out = []
    for program, pv in await _selecting_programs(ctx.session, loc):
        target = linter.Program(pv.input_schema, pv.program_document, program.program_code)
        for gap in linter.unsatisfied(loc.version.input_contract, target):
            out.append(f"{program.program_code}:v{pv.version_no}:{gap['fact']}:{gap['reason']}")
    return out


async def _retire_blockers(ctx: Context, loc: Located) -> list[str]:
    if loc.artefact_type != SURVEY:
        return []  # a module or style only stops being available for new pins
    return (
        ["SELECTED_BY_LIVE_SURVEY_SELECTION"] if await _selecting_programs(ctx.session, loc) else []
    )


# --- documents and hashes -------------------------------------------------------------------


def comparable(document: Any) -> Any:
    """A survey document as people compare it: sections, wording and pins. The compiled routing
    and the copies of pinned content are derived, so they are left out; a pin keeps the
    fingerprint of the content it points to."""
    if not isinstance(document, dict):
        return document
    out = {k: v for k, v in document.items() if k not in ("graph", "input_contract")}
    sections = []
    for raw in document.get("sections", []) or []:
        if isinstance(raw, dict) and "module" in raw:
            item = {k: v for k, v in raw.items() if k != "resolved"}
            if isinstance(raw.get("resolved"), dict):
                item["module"] = {
                    **raw["module"],
                    "content_hash": raw["resolved"].get("content_hash"),
                }
            sections.append(item)
        else:
            sections.append(raw)
    out["sections"] = sections
    if isinstance(document.get("profile"), dict):
        profile = {k: v for k, v in document["profile"].items() if k != "resolved"}
        if isinstance(document["profile"].get("resolved"), dict):
            profile["content_hash"] = document["profile"]["resolved"].get("content_hash")
        out["profile"] = profile
    return out


def authoring_form(document: Any) -> Any:
    """A frozen survey document turned back into what an author edits (for a copy)."""
    out = comparable(copy.deepcopy(document))
    if isinstance(out, dict):
        for raw in out.get("sections", []) or []:
            if isinstance(raw, dict) and isinstance(raw.get("module"), dict):
                raw["module"].pop("content_hash", None)
        if isinstance(out.get("profile"), dict):
            out["profile"].pop("content_hash", None)
    return out


def _documents(v: Any) -> dict[str, Any]:
    document = v.definition_document
    if isinstance(v, SurveyVersion):
        document = comparable(document) if document is not None else {}
    return {"definition_document": document}


async def _compared(session: AsyncSession, loc: Located) -> dict[str, Any]:
    """What reviewers compare. The storage format marker is not content, so it is left out."""
    out = await _compared_documents(session, loc)
    document = out.get("definition_document")
    if isinstance(document, dict):
        out["definition_document"] = {
            k: v for k, v in document.items() if k != "definition_schema_version"
        }
    return out


async def _compared_documents(session: AsyncSession, loc: Located) -> dict[str, Any]:
    """A survey for the difference view. A frozen version carries the fingerprint of each pin;
    for a draft the same fingerprints are looked up, so a pin that moved to another version of
    a module shows the version number and the content fingerprint on both sides."""
    v = loc.version
    out = _documents(v)
    if not isinstance(v, SurveyVersion) or v.state != "DRAFT":
        return out
    resolved = await resolve(
        session, loc.organisation_id, loc.market_code, v.definition_document, frozen=False
    )
    document = out["definition_document"]
    by_alias = {d["alias"]: d["content_hash"] for d in resolved.dependencies if d["alias"]}
    sections = []
    for raw in document.get("sections", []) or []:
        if isinstance(raw, dict) and isinstance(raw.get("module"), dict):
            known = by_alias.get(str(raw.get("alias")))
            raw = {**raw, "module": {**raw["module"], **({"content_hash": known} if known else {})}}
        sections.append(raw)
    document = {**document, "sections": sections}
    style = next((d for d in resolved.dependencies if d["artefact_type"] == PROFILE), None)
    if style is not None and isinstance(document.get("profile"), dict):
        document["profile"] = {**document["profile"], "content_hash": style["content_hash"]}
    return {"definition_document": document}


def _hash_fields(loc: Located) -> dict[str, Any]:
    v = loc.version
    out: dict[str, Any] = {
        "title": v.title,
        "test_only": v.test_only,
        "definition_document": v.definition_document,
    }
    if loc.artefact_type == MODULE:
        out["kind"] = v.kind
    return out


for _type in STUDIO_TYPES:
    lifecycle.HOOKS[_type] = Hooks(
        findings=_findings,
        freeze=_freeze,
        publish_blockers=_publish_blockers,
        retire_blockers=_retire_blockers,
        documents=_documents,
        hash_fields=_hash_fields,
        compared=_compared,
    )


# --- creating and saving --------------------------------------------------------------------


async def create_artefact(
    ctx: Context, artefact_type: str, code: str, market: str, title: str, kind: str | None = None
) -> Any:
    """A new module, conversation style or survey, with its first draft (version 1)."""
    _model, _parent_col, parent, code_attr = TABLES[artefact_type]
    exists = await ctx.session.scalar(
        select(parent.id).where(
            parent.organisation_id == ctx.organisation_id,
            getattr(parent, code_attr) == code,
            parent.market_code == market,
        )
    )
    if exists is not None:
        raise conflict("CONFLICT")
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organisation_id": ctx.organisation_id,
        code_attr: code,
        "market_code": market,
        "title": title,
        "created_at": ctx.now,
    }
    if artefact_type != SURVEY:
        values["created_by"] = ctx.actor.actor_ref
    row = parent(**values)
    ctx.session.add(row)
    await ctx.session.flush()
    ctx.audits.append(
        AuditEntry(
            action="config.artefact.created",
            outcome="SUCCEEDED",
            actor_type=ctx.actor.actor_type,
            actor_ref=ctx.actor.actor_ref,
            entity_type=artefact_type.lower(),
            entity_ref=str(row.id),
            details={
                "artefact_type": artefact_type,
                "artefact_id": str(row.id),
                "code": code,
                "market_code": market,
            },
        )
    )
    await _new_draft(ctx, artefact_type, row, None, kind)
    await lifecycle.finish(ctx)
    return row


async def _starting_survey(ctx: Context, survey: Survey) -> dict[str, Any]:
    """An empty survey starts with the market's conversation style when there is exactly one
    live style, and with that style's verification module when the style requires verification
    (§11.1 rule 3). With several styles the author chooses; nothing is guessed."""
    document = defaults.empty_survey(survey.title)
    rows = list(
        (
            await ctx.session.execute(
                select(ConversationProfile, ConversationProfileVersion)
                .join(
                    ConversationProfileVersion,
                    ConversationProfileVersion.profile_id == ConversationProfile.id,
                )
                .where(
                    ConversationProfile.organisation_id == ctx.organisation_id,
                    ConversationProfile.market_code == survey.market_code,
                    ConversationProfileVersion.state == "ACTIVE",
                )
            )
        ).all()
    )
    if len(rows) != 1:
        return document
    profile, pv = rows[0]
    document["profile"] = {"profile_code": profile.profile_code, "version_no": pv.version_no}
    section = await identity_section(
        ctx.session, ctx.organisation_id, survey.market_code, pv.definition_document
    )
    if section is not None:
        document["sections"].append(section)
    return document


async def identity_section(
    session: AsyncSession, organisation_id: uuid.UUID, market: str, profile_definition: Any
) -> dict[str, Any] | None:
    """The style's default verification module as a section, when the style requires one."""
    if not isinstance(profile_definition, dict):
        return None
    code = profile_definition.get("default_identity_module_code")
    if profile_definition.get("identity_verification") != "REQUIRED" or not code:
        return None
    module, _v, live = await _module_version(session, organisation_id, market, code, 0)
    if module is None or live is None:
        return None
    return {
        "alias": "verification",
        "module": {"module_code": module.module_code, "version_no": live},
    }


async def _reference_for_copy(ctx: Context, artefact: Any, source: Any) -> uuid.UUID | None:
    """The program a copied draft is written for. A draft keeps its own choice; a published
    version no longer has one (it is a drafting aid, §4.3), so the copy starts with a live
    program version of the market that provides every customer field the source reads."""
    if source is None:
        return None
    if source.reference_program_version_id is not None:
        chosen: uuid.UUID = source.reference_program_version_id
        return chosen
    if not source.input_contract:
        return None
    rows = await ctx.session.execute(
        select(ProgramVersion, Program)
        .join(Program, Program.id == ProgramVersion.program_id)
        .where(
            Program.organisation_id == ctx.organisation_id,
            Program.market_code == artefact.market_code,
            ProgramVersion.state == "ACTIVE",
        )
        .order_by(Program.program_code)
    )
    for pv, program in rows:
        target = linter.Program(pv.input_schema, pv.program_document, program.program_code)
        if not linter.unsatisfied(source.input_contract, target):
            found: uuid.UUID = pv.id
            return found
    return None


async def create_draft(
    ctx: Context, artefact_type: str, artefact_id: uuid.UUID, based_on: Located | None
) -> Located:
    parent = TABLES[artefact_type][2]
    s = ctx.session
    artefact = (
        await s.execute(
            select(parent)
            .where(parent.id == artefact_id, parent.organisation_id == ctx.organisation_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if artefact is None:
        raise ProblemError(404, "NOT_FOUND")
    if await lifecycle.has_state(s, artefact_type, artefact.id, ("DRAFT",)):
        raise conflict("DRAFT_EXISTS")
    loc = await _new_draft(ctx, artefact_type, artefact, based_on, None)
    await lifecycle.finish(ctx)
    return loc


async def _new_draft(
    ctx: Context, artefact_type: str, artefact: Any, based_on: Located | None, kind: str | None
) -> Located:
    model, parent_col, _parent, _code = TABLES[artefact_type]
    s = ctx.session
    source = based_on.version if based_on else None
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        parent_col: artefact.id,
        "version_no": await lifecycle.next_version_no(s, artefact_type, artefact.id),
        "state": "DRAFT",
        "title": artefact.title,
        "test_only": True,  # read-only in CP-03 (configuration-authoring.md §7.5)
        "content_hash": sha256_jcs({"draft": True}),
        "based_on_version_id": source.id
        if source is not None and based_on is not None and based_on.artefact.id == artefact.id
        else None,
        "created_at": ctx.now,
        "created_by": ctx.actor.actor_ref,
        "updated_at": ctx.now,
        "updated_by": ctx.actor.actor_ref,
        "hash_version": lifecycle.HASH_VERSION,
        "row_version": 0,
    }
    if artefact_type == SURVEY:
        if source is not None and source.definition_document is not None:
            document = authoring_form(source.definition_document)
            if based_on is not None and based_on.artefact.id != artefact.id:
                document.setdefault("metadata", {})["title"] = artefact.title
        else:
            document = await _starting_survey(ctx, artefact)
        values["definition_document"] = document
        values["definition_schema_version"] = 2
        values["reference_program_version_id"] = await _reference_for_copy(ctx, artefact, source)
    elif artefact_type == MODULE:
        latest = await s.scalar(
            select(QuestionModuleVersion.kind)
            .where(QuestionModuleVersion.module_id == artefact.id)
            .order_by(QuestionModuleVersion.version_no.desc())
            .limit(1)
        )
        kind = source.kind if source is not None else (latest or kind or "STANDARD")
        values["kind"] = kind
        values["reference_program_version_id"] = await _reference_for_copy(ctx, artefact, source)
        values["definition_document"] = (
            copy.deepcopy(source.definition_document)
            if source is not None
            else defaults.empty_module(kind, artefact.title)
        )
    else:
        values["definition_document"] = (
            copy.deepcopy(source.definition_document)
            if source is not None
            else defaults.starter_profile(artefact.title)
        )
    version = model(**values)
    s.add(version)
    await s.flush()
    loc = Located(artefact_type, version, artefact)
    version.content_hash = lifecycle.content_hash(loc)
    if artefact_type == SURVEY:
        resolved = await resolve(
            s, ctx.organisation_id, artefact.market_code, version.definition_document, frozen=False
        )
        await _write_pins(s, version, resolved)
    await lifecycle.add_author(ctx, loc)
    await lifecycle.record_event(ctx, loc, None, "DRAFT", "CREATE")
    lifecycle.record_audit(
        ctx, "created", loc, to_state="DRAFT", based_on_version_id=values["based_on_version_id"]
    )
    return loc


def document_size(document: Any) -> int:
    return len(rfc8785.dumps(document))


async def save_draft(
    ctx: Context,
    artefact_type: str,
    version_id: uuid.UUID,
    expected_row_version: int,
    document: dict[str, Any],
    *,
    title: str | None = None,
    reference_program_version_id: uuid.UUID | None = None,
) -> Located:
    """Save a draft (L2). A draft may be incomplete: only the envelope and the size are checked
    here; what is wrong with the content is reported by validation."""
    if document_size(document) > lifecycle.MAX_DOCUMENT_BYTES:
        raise ProblemError(413, "PAYLOAD_TOO_LARGE")
    loc = await lifecycle.locked(ctx, artefact_type, version_id)
    lifecycle.expect(loc, expected_row_version, "DRAFT")
    v = loc.version
    reference_missing = (
        artefact_type != PROFILE
        and reference_program_version_id is not None
        and await reference_program(ctx.session, ctx.organisation_id, reference_program_version_id)
        is None
    )
    if reference_missing:
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            errors=[{"pointer": "/reference_program_version_id", "code": "unknown_version"}],
        )
    v.definition_document = document
    if artefact_type == SURVEY:
        v.title = title or v.title
        v.reference_program_version_id = reference_program_version_id
        resolved = await resolve(
            ctx.session, ctx.organisation_id, loc.market_code, document, frozen=False
        )
        await _write_pins(ctx.session, v, resolved)
    else:
        if isinstance(document.get("title"), str) and 0 < len(document["title"]) <= 120:
            v.title = document["title"]
        if artefact_type == MODULE:
            v.reference_program_version_id = reference_program_version_id
            if document.get("kind") in KINDS:
                v.kind = document["kind"]
    return await lifecycle.saved(ctx, loc)


# --- read models ----------------------------------------------------------------------------


def market_predicate(parent: Any, scopes: list[Scope] | None) -> ColumnElement[bool]:
    """Modules, styles and surveys are scoped by market."""
    if scopes is None:
        return true()
    if not scopes:
        return false()
    parts: list[ColumnElement[bool]] = []
    for sc in scopes:
        parts.append(
            parent.market_code.in_(sc.market_codes) if sc.market_codes is not None else true()
        )
    return or_(*parts)


async def list_artefacts(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    artefact_type: str,
    *,
    scopes: list[Scope] | None,
    market_code: str | None,
    state: str | None,
    kind: str | None,
    after: tuple[str, str] | None,
    limit: int,
    include_unused: bool = False,
) -> tuple[list[Any], bool]:
    model, parent_col, parent, code_attr = TABLES[artefact_type]
    code = getattr(parent, code_attr)
    stmt = select(parent).where(
        parent.organisation_id == organisation_id, market_predicate(parent, scopes)
    )
    if not include_unused:
        # An item whose every version was discarded before it ever went live is an unused
        # shell. It is kept (nothing is deleted) but left out of everyday lists.
        stmt = stmt.where(
            parent.id.in_(
                select(getattr(model, parent_col)).where(
                    or_(model.state != "ARCHIVED", model.activated_at.is_not(None))
                )
            )
        )
    if market_code is not None:
        stmt = stmt.where(parent.market_code == market_code)
    conditions = []
    if state is not None:
        conditions.append(model.state == state)
    if kind is not None and artefact_type == MODULE:
        conditions.append(model.kind == kind)
    if conditions:
        stmt = stmt.where(
            parent.id.in_(select(getattr(model, parent_col)).where(and_(*conditions)))
        )
    if after is not None:
        stmt = stmt.where(tuple_(code, parent.market_code) > after)
    rows = list(
        (await session.execute(stmt.order_by(code, parent.market_code).limit(limit + 1))).scalars()
    )
    return rows[:limit], len(rows) > limit


async def module_kind(session: AsyncSession, module_id: uuid.UUID) -> str:
    kind = await session.scalar(
        select(QuestionModuleVersion.kind)
        .where(QuestionModuleVersion.module_id == module_id)
        .order_by(QuestionModuleVersion.version_no.desc())
        .limit(1)
    )
    return str(kind or "STANDARD")


async def usage(
    session: AsyncSession,
    loc: Located,
    *,
    scopes: list[Scope] | None,
    after: tuple[str, int, int] | None,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Survey versions that pin this module or conversation style version ("where used")."""
    stmt: Any
    if loc.artefact_type == MODULE:
        stmt = (
            select(Survey, SurveyVersion, SurveyModuleRef.position, SurveyModuleRef.alias)
            .join(SurveyVersion, SurveyVersion.survey_id == Survey.id)
            .join(SurveyModuleRef, SurveyModuleRef.survey_version_id == SurveyVersion.id)
            .where(SurveyModuleRef.module_version_id == loc.version.id)
        )
    else:
        stmt = (
            select(Survey, SurveyVersion)
            .join(SurveyVersion, SurveyVersion.survey_id == Survey.id)
            .where(SurveyVersion.conversation_profile_version_id == loc.version.id)
        )
    stmt = stmt.where(
        Survey.organisation_id == loc.organisation_id, market_predicate(Survey, scopes)
    )
    rows = list((await session.execute(stmt)).all())
    items = []
    for row in rows:
        survey, sv = row[0], row[1]
        items.append(
            {
                "survey_id": survey.id,
                "survey_code": survey.survey_code,
                "market_code": survey.market_code,
                "survey_version_id": sv.id,
                "version_no": sv.version_no,
                "state": sv.state,
                "availability": "WITHDRAWN" if sv.state == "WITHDRAWN" else "AVAILABLE",
                "position": row[2] if len(row) > 2 else None,
                "alias": row[3] if len(row) > 3 else None,
            }
        )
    items.sort(key=lambda x: (x["survey_code"], x["version_no"], x["position"] or 0))
    if after is not None:
        items = [
            x for x in items if (x["survey_code"], x["version_no"], x["position"] or 0) > after
        ]
    return items[:limit], len(items) > limit


async def survey_graph(ctx: Context, loc: Located) -> dict[str, Any]:
    """The routing picture's data (§5.5): compiled on demand for a draft; for a frozen version
    it is rebuilt from the frozen, self-contained document and equals the stored graph."""
    result, _resolved = await check_survey(ctx, loc)
    g = result.graph
    return {
        "survey_version_id": loc.version.id,
        "row_version": loc.version.row_version,
        "compiler_version": graphs.COMPILER_VERSION,
        "stored": loc.version.state != "DRAFT",
        "start_node_id": graphs.START,
        "nodes": graphs.api_nodes(g),
        "edges": graphs.display_edges(g),
        "path_summary": graphs.path_summary(g),
    }


async def survey_preview(
    ctx: Context,
    loc: Located,
    program: linter.Program,
    *,
    language: str,
    variables: dict[str, Any],
    sample_answers: dict[str, Any],
    identity_gate: str | None,
    identity_failed_attempts: int = 0,
    customer_event: str | None = None,
    customer_event_at: str | None = None,
) -> dict[str, Any]:
    v = loc.version
    resolved = await resolve(
        ctx.session,
        loc.organisation_id,
        loc.market_code,
        v.definition_document,
        frozen=v.state != "DRAFT",
    )
    errors = preview.answer_errors(resolved.sections, sample_answers)
    if customer_event_at is not None and not any(
        sec.qualified(str(step.get("key"))) == customer_event_at
        for sec in resolved.sections
        for step in sec.steps
        if step.get("type") != "STATEMENT"
    ):
        errors.append({"pointer": "/customer_event_at", "code": "unknown_question"})
    if errors:
        raise ProblemError(422, "VALIDATION_FAILED", errors=errors[:100])
    doc = v.definition_document if isinstance(v.definition_document, dict) else {}
    ref = as_dict(doc.get("profile"))
    overrides = as_dict(ref.get("overrides"))
    exposure = as_dict(doc.get("variable_exposure"))
    fallbacks = as_dict(doc.get("token_fallbacks"))
    walked = preview.walk(
        sections=resolved.sections,
        profile=resolved.profile or {},
        overrides=overrides,
        program=program,
        exposure={str(k): str(x) for k, x in exposure.items()},
        fallbacks=fallbacks,
        variables=variables,
        sample_answers=sample_answers,
        identity_gate=identity_gate,
        identity_failed_attempts=identity_failed_attempts,
        language=language,
        customer_event=customer_event,
        customer_event_at=customer_event_at,
    )
    status, disposition = preview.completion(walked.ended_at)
    return {
        "survey_version_id": v.id,
        "row_version": v.row_version,
        "language": language,
        "turns": walked.turns[:1000],
        "skipped": walked.skipped[:1000],
        "ended_at": walked.ended_at,
        "awaiting_step_key": walked.awaiting,
        "completion": status,
        "conversation_disposition": disposition,
        "mandatory_not_asked": walked.mandatory_not_asked[:500],
    }


async def expected_sections(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    market: str,
    survey_version_id: uuid.UUID | None,
    program: linter.Program,
    lookup: Any,
) -> list[dict[str, Any]]:
    """Sections of a published survey version expected to apply, from intake information only.
    The survey is read as frozen: exactly the module versions it pinned, whatever is live now."""
    v = await session.get(SurveyVersion, survey_version_id) if survey_version_id else None
    if v is None or not isinstance(v.definition_document, dict):
        return []
    resolved = await resolve(session, organisation_id, market, v.definition_document, frozen=True)
    return preview.expected_sections(resolved.sections, program, lookup)

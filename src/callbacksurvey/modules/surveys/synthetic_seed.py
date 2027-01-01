"""CP-03 synthetic fixture set (local/test only): library modules, conversation styles and
executable surveys for the two synthetic programs.

**How it is loaded (owner direction, close of Milestone 1).** Nothing is inserted behind the
lifecycle. Every fixture version is created, saved, submitted for approval, approved and
published by the same services the application uses, so each has its validation report, release
evidence, review record, lifecycle events and audit rows. Two synthetic fixture actors are used,
`system:fixture-maker` and `system:fixture-checker`, so the no-author-approves rule holds here
too; both are labelled "System setup" on screen and are not people.

**The seeded approved program version.** The CP-02 seed left one program version APPROVED (a
schema-evolution fixture from before reviews existed), which blocked any new submission for that
program. The manifest names that program and the fixture publishes the version with the ordinary
Publish command (APPROVED -> ACTIVE, the previous version -> SUPERSEDED, with lifecycle events
and audit). No approval or review record is invented for it: its history shows honestly that it
was approved by the CP-02 seed and published by the fixture. Existing cases keep the versions
they are pinned to.

Idempotent: anything that already exists is left exactly as it is.

**Corrections to published fixtures.** A published version is never edited. When a fixture's
content is corrected (its manifest entry carries a higher `revision`), the corrected content is
published as a new version through the same create-save-submit-approve-publish path, and the
surveys that pin it are published again pinning the new version. Existing cases keep what they
are pinned to.

**Survey selection set (Milestone 3).** Calculated fields and a changed customer-field schema
are published as a new program version; the selection rules and their test scenarios as a new
rule-set version of the live program version.

**Configuration a person authored is never touched (owner rule, Milestone 3 closure).** A draft,
a submission or an approved version in the way of a fixture stops that fixture: the loader
reports the conflict and changes nothing. Setting such versions aside (with the ordinary Discard,
Cancel submission and Retire commands, never by editing rows) is possible only in the isolated
test schema, where automated tests own all the data; in the development schema it needs the
owner's separate, explicit approval and is not offered by any command.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from sqlalchemy import select

from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.core.dbtarget import require_test_target
from callbacksurvey.modules.audit.writer import AuditWriter
from callbacksurvey.modules.configuration import lifecycle
from callbacksurvey.modules.configuration.lifecycle import (
    MODULE,
    PROFILE,
    PROGRAM,
    RULE_SET,
    SURVEY,
    TABLES,
    Actor,
    Context,
)
from callbacksurvey.modules.configuration.models import (
    AssignmentRuleVersion,
    ConversationProfile,
    ConversationProfileVersion,
    Program,
    ProgramVersion,
    QuestionModule,
    QuestionModuleVersion,
)
from callbacksurvey.modules.organisation.models import Organisation
from callbacksurvey.modules.surveys import service as studio

DEFAULT_MANIFEST = Path(__file__).resolve().parents[4] / "seed" / "synthetic-cp03.json"
MAKER = Actor("SYSTEM", "system:fixture-maker")
CHECKER = Actor("SYSTEM", "system:fixture-checker")
NOTE = "Synthetic fixture: loaded through the authoring and lifecycle services"
_REVISION = re.compile(r"fixture revision (\d+)")


class SeedRefusedError(RuntimeError):
    pass


def load_manifest(path: Path = DEFAULT_MANIFEST) -> dict[str, Any]:
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise SeedRefusedError("fixture manifest must be an object")
    return data


def _note(revision: int) -> str:
    return NOTE if revision <= 1 else f"{NOTE} (fixture revision {revision})"


class _Loader:
    """One fixture run: every step goes through the services the application itself uses."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        org: Organisation,
        market: str,
        replace_drafts: bool,
        clear_candidates: bool = False,
    ) -> None:
        self.db, self.org, self.market = db, org, market
        self.specs = settings.callbacksurvey_specs_path
        self.writer = AuditWriter(org.id, org.organisation_code, settings.audit_checkpoint_every)
        self.replace_drafts = replace_drafts
        self.clear_candidates = clear_candidates
        self.counts = {
            "program_versions_published": 0,
            "profiles": 0,
            "modules": 0,
            "surveys": 0,
            "revised": 0,
            "rule_sets": 0,
            "drafts_set_aside": 0,
        }

    def context(self, session: Any, actor: Actor) -> Context:
        return Context(
            session=session,
            organisation_id=self.org.id,
            actor=actor,
            writer=self.writer,
            now=self.writer.clock.now(),
            specs_path=self.specs,
        )

    def read(self, relative: str) -> Any:
        return json.loads((Path(self.specs) / relative).read_text())

    async def live_program_version(self, code: str | None) -> ProgramVersion | None:
        if code is None:
            return None
        async with self.db.session() as s:
            return (
                await s.execute(
                    select(ProgramVersion)
                    .join(Program, Program.id == ProgramVersion.program_id)
                    .where(
                        Program.organisation_id == self.org.id,
                        Program.program_code == code,
                        Program.market_code == self.market,
                        ProgramVersion.state == "ACTIVE",
                    )
                )
            ).scalar_one_or_none()

    async def _release(
        self, artefact_type: str, version_id: Any, row_version: int, what: str, note: str
    ) -> None:
        """Validate, submit, approve and publish one draft (or program bundle)."""
        async with self.db.session() as s:
            loc = await lifecycle.locate(s, self.org.id, artefact_type, version_id)
            assert loc is not None  # noqa: S101 - just created
            found = await lifecycle.findings(self.context(s, MAKER), loc)
        errors = sorted({f"{f.code} {f.pointer} {f.params}" for f in found if f.severity == "E"})
        if errors:
            raise SeedRefusedError(f"fixture {what} does not validate: {errors[:5]}")
        acknowledged = frozenset(f.ref for f in found if f.severity == "W")
        async with self.db.unit_of_work() as s:
            pending = await lifecycle.submit(
                self.context(s, MAKER), artefact_type, version_id, row_version, note, acknowledged
            )
            row_version, content_hash = pending.version.row_version, pending.version.content_hash
        async with self.db.unit_of_work() as s:
            approved = await lifecycle.approve(
                self.context(s, CHECKER), artefact_type, version_id, row_version, content_hash, note
            )
            row_version = approved.version.row_version
        async with self.db.unit_of_work() as s:
            await lifecycle.publish(
                self.context(s, CHECKER), artefact_type, version_id, row_version
            )

    async def _make_way(self, artefact_type: str, versions: list[Any], what: str) -> None:
        """Versions in the way of a fixture are never removed silently.

        A draft: stop, or (when told to) discard it with the ordinary Discard command. A version
        waiting for approval or approved but not live: stop, or (browser-test data only) cancel
        the submission or retire it with the ordinary commands. Nothing is deleted either way."""
        for v in versions:
            if v.state == "DRAFT":
                if not self.replace_drafts:
                    raise SeedRefusedError(
                        f"conflict: {what} has a draft in progress (version {v.version_no}). "
                        "The fixture was not loaded and the draft was not changed. Publish or "
                        "discard the draft yourself, then run the seed again"
                    )
                async with self.db.unit_of_work() as s:
                    await lifecycle.discard(
                        self.context(s, MAKER), artefact_type, v.id, v.row_version
                    )
                self.counts["drafts_set_aside"] += 1
            elif v.state in ("PENDING_APPROVAL", "APPROVED"):
                if not self.clear_candidates:
                    raise SeedRefusedError(
                        f"{what} has a version waiting for approval or waiting to go live; "
                        "decide on it in Approvals, then run the seed again"
                    )
                async with self.db.unit_of_work() as s:
                    if v.state == "PENDING_APPROVAL":
                        await lifecycle.cancel_submission(
                            self.context(s, MAKER), artefact_type, v.id, v.row_version, NOTE
                        )
                    else:
                        await lifecycle.retire(
                            self.context(s, CHECKER),
                            artefact_type,
                            v.id,
                            v.row_version,
                            "SYNTHETIC_TEST_CLEANUP",
                            lifecycle.RetireFacts(),
                        )
                self.counts["drafts_set_aside"] += 1

    async def _follow_live(self, document: dict[str, Any]) -> dict[str, Any]:
        """A survey fixture pins the live version of each style and module it names."""
        async with self.db.session() as s:
            ref = document.get("profile")
            if isinstance(ref, dict):
                live = await s.scalar(
                    select(ConversationProfileVersion.version_no)
                    .join(
                        ConversationProfile,
                        ConversationProfile.id == ConversationProfileVersion.profile_id,
                    )
                    .where(
                        ConversationProfile.organisation_id == self.org.id,
                        ConversationProfile.market_code == self.market,
                        ConversationProfile.profile_code == ref.get("profile_code"),
                        ConversationProfileVersion.state == "ACTIVE",
                    )
                )
                if live is not None:
                    ref["version_no"] = live
            for section in document.get("sections", []):
                pin = section.get("module") if isinstance(section, dict) else None
                if not isinstance(pin, dict):
                    continue
                live = await s.scalar(
                    select(QuestionModuleVersion.version_no)
                    .join(QuestionModule, QuestionModule.id == QuestionModuleVersion.module_id)
                    .where(
                        QuestionModule.organisation_id == self.org.id,
                        QuestionModule.market_code == self.market,
                        QuestionModule.module_code == pin.get("module_code"),
                        QuestionModuleVersion.state == "ACTIVE",
                    )
                )
                if live is not None:
                    pin["version_no"] = live
        return document

    async def item(self, artefact_type: str, key: str, item: dict[str, Any]) -> None:
        """Create and publish a fixture, or publish its corrected content as a new version."""
        model, parent_col, parent, code_attr = TABLES[artefact_type]
        revision = int(item.get("revision", 1))
        async with self.db.session() as s:
            artefact = (
                await s.execute(
                    select(parent).where(
                        parent.organisation_id == self.org.id,
                        getattr(parent, code_attr) == item["code"],
                        parent.market_code == self.market,
                    )
                )
            ).scalar_one_or_none()
            versions = (
                list(
                    (
                        await s.execute(
                            select(model).where(getattr(model, parent_col) == artefact.id)
                        )
                    ).scalars()
                )
                if artefact is not None
                else []
            )
        if artefact is not None:
            loaded = max(
                [
                    int(m.group(1)) if (m := _REVISION.search(v.change_note or "")) else 1
                    for v in versions
                    if v.created_by == MAKER.actor_ref and v.state != "DRAFT"
                ],
                default=revision,  # not a fixture of ours: leave it exactly as it is
            )
            if loaded >= revision:
                return
        document = self.read(item["file"])
        if artefact_type == SURVEY:
            document = await self._follow_live(document)
        reference = await self.live_program_version(item.get("program"))
        reference_id = reference.id if reference else None
        if artefact is None:
            async with self.db.unit_of_work() as s:
                artefact = await studio.create_artefact(
                    self.context(s, MAKER),
                    artefact_type,
                    item["code"],
                    self.market,
                    item["title"],
                    document.get("kind"),
                )
            self.counts[key] += 1
        else:
            await self._make_way(artefact_type, versions, item["code"])
            async with self.db.unit_of_work() as s:
                await studio.create_draft(self.context(s, MAKER), artefact_type, artefact.id, None)
            self.counts["revised"] += 1
        async with self.db.session() as s:
            refs = await lifecycle.version_refs(s, artefact.id, artefact_type)
        draft = refs["draft_version"]
        async with self.db.unit_of_work() as s:
            saved = await studio.save_draft(
                self.context(s, MAKER),
                artefact_type,
                draft.id,
                draft.row_version,
                document,
                title=item["title"],
                reference_program_version_id=reference_id,
            )
            version_id, row_version = saved.version.id, saved.version.row_version
        await self._release(artefact_type, version_id, row_version, item["code"], _note(revision))

    async def program(self, item: dict[str, Any]) -> None:
        """Calculated fields (and a changed customer-field schema) as a new program version."""
        live = await self.live_program_version(item["code"])
        if live is None:
            raise SeedRefusedError(f"program {item['code']} has no live version")
        schema = self.read(item["input_schema"]) if item.get("input_schema") else live.input_schema
        wanted = self.read(item["program_document"])
        document = {**live.program_document, **wanted}
        if live.input_schema == schema and live.program_document.get("derived_facts") == wanted.get(
            "derived_facts"
        ):
            return
        async with self.db.session() as s:
            drafts = list(
                (
                    await s.execute(
                        select(ProgramVersion).where(
                            ProgramVersion.program_id == live.program_id,
                            ProgramVersion.state.in_(("DRAFT", "PENDING_APPROVAL", "APPROVED")),
                        )
                    )
                ).scalars()
            )
        await self._make_way(PROGRAM, drafts, item["code"])
        async with self.db.unit_of_work() as s:
            ctx = self.context(s, MAKER)
            based_on = await lifecycle.locate(s, self.org.id, PROGRAM, live.id)
            created = await lifecycle.create_program_draft(ctx, live.program_id, based_on, True)
            version_id, row_version = created.version.id, created.version.row_version
        async with self.db.unit_of_work() as s:
            saved = await lifecycle.save_program_draft(
                self.context(s, MAKER),
                version_id,
                row_version,
                input_schema=schema,
                program_document=document,
                manual_intake_allowed=live.manual_intake_allowed,
            )
            row_version = saved.version.row_version
        await self._release(PROGRAM, version_id, row_version, item["code"], NOTE)
        self.counts["program_versions_published"] += 1

    async def rules(self, item: dict[str, Any]) -> None:
        """Selection rules and their test scenarios as a new rule-set version."""
        live = await self.live_program_version(item["code"])
        assert live is not None  # noqa: S101 - checked by `program`
        document, scenarios = self.read(item["rules"]), self.read(item["scenarios"])
        async with self.db.session() as s:
            existing = list(
                (
                    await s.execute(
                        select(AssignmentRuleVersion).where(
                            AssignmentRuleVersion.program_version_id == live.id,
                            AssignmentRuleVersion.state.in_(
                                ("ACTIVE", "DRAFT", "PENDING_APPROVAL", "APPROVED")
                            ),
                        )
                    )
                ).scalars()
            )
        active = next((r for r in existing if r.state == "ACTIVE"), None)
        if (
            active is not None
            and active.rule_document == document
            and active.test_scenarios == scenarios
        ):
            return
        await self._make_way(
            RULE_SET,
            [r for r in existing if r.state != "ACTIVE"],
            f"survey selection of {item['code']}",
        )
        async with self.db.unit_of_work() as s:
            created = await lifecycle.create_rule_set_draft(self.context(s, MAKER), live.id, None)
            version_id, row_version = created.version.id, created.version.row_version
        async with self.db.unit_of_work() as s:
            saved = await lifecycle.save_rule_set_draft(
                self.context(s, MAKER), version_id, row_version, document, scenarios
            )
            row_version = saved.version.row_version
        await self._release(RULE_SET, version_id, row_version, f"rules {item['code']}", NOTE)
        self.counts["rule_sets"] += 1


async def seed_cp03(
    db: Database,
    settings: Settings,
    org: Organisation,
    manifest: dict[str, Any] | None = None,
    *,
    selection: bool = False,
    replace_drafts: bool = False,
    clear_candidates: bool = False,
) -> dict[str, int]:
    """Load the CP-03 fixture set. `selection` adds the Milestone 3 survey selection set."""
    if not settings.synthetic_allowed:
        raise SeedRefusedError(
            "synthetic fixtures are permitted only when APP_ENV is local or test"
        )
    if replace_drafts or clear_candidates:
        # Only automated tests, which own every row of the isolated test schema, may set
        # existing versions aside. Raises for any other destination.
        require_test_target(db.target)
    manifest = manifest or load_manifest()
    run = _Loader(db, settings, org, str(manifest["market_code"]), replace_drafts, clear_candidates)

    # 1. The seeded approved program version goes live through the ordinary Publish command.
    for code in manifest.get("publish_seeded_approved_program_versions", []):
        async with db.session() as s:
            row = (
                await s.execute(
                    select(ProgramVersion)
                    .join(Program, Program.id == ProgramVersion.program_id)
                    .where(
                        Program.organisation_id == org.id,
                        Program.program_code == code,
                        Program.market_code == run.market,
                        ProgramVersion.state == "APPROVED",
                        ProgramVersion.created_by == "system:seed",
                    )
                )
            ).scalar_one_or_none()
        if row is not None:
            async with db.unit_of_work() as s:
                await lifecycle.publish(run.context(s, CHECKER), PROGRAM, row.id, row.row_version)
            run.counts["program_versions_published"] += 1

    # 2. Styles first, then modules, then the surveys that pin them.
    for artefact_type, key in ((PROFILE, "profiles"), (MODULE, "modules"), (SURVEY, "surveys")):
        for item in manifest[key]:
            await run.item(artefact_type, key, item)

    # 3. Survey selection: calculated fields, then what the rules select, then the rules.
    extra = manifest.get("selection") if selection else None
    if isinstance(extra, dict):
        for item in extra.get("programs", []):
            await run.program(item)
        for artefact_type, key in ((MODULE, "modules"), (SURVEY, "surveys")):
            for item in extra.get(key, []):
                await run.item(artefact_type, key, item)
        for item in extra.get("programs", []):
            await run.rules(item)
    return run.counts

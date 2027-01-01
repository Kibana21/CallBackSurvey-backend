"""Data-driven synthetic CP-02 seed (local/test only). Reads `seed/synthetic-cp02.json` and the
program schemas it references in the specs repository; validates every document through the
configuration loader. Idempotent: existing programs, versions, surveys and sources are kept."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy import select

from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.modules.audit.writer import AuditWriter
from callbacksurvey.modules.configuration import service as configuration
from callbacksurvey.modules.configuration.models import ProgramVersion, SurveyVersion
from callbacksurvey.modules.organisation.models import Organisation
from callbacksurvey.modules.sources import service as sources

DEFAULT_MANIFEST = Path(__file__).resolve().parents[4] / "seed" / "synthetic-cp02.json"
SYSTEM = sources.Actor("SYSTEM", "system:seed")


class SeedRefusedError(RuntimeError):
    pass


def load_manifest(path: Path = DEFAULT_MANIFEST) -> dict[str, Any]:
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise SeedRefusedError("seed manifest must be an object")
    return data


async def seed_cp02(
    db: Database, settings: Settings, org: Organisation, manifest: dict[str, Any] | None = None
) -> dict[str, int]:
    if not settings.synthetic_allowed:
        raise SeedRefusedError("synthetic seed is permitted only when APP_ENV is local or test")
    manifest = manifest or load_manifest()
    specs = settings.callbacksurvey_specs_path
    writer = AuditWriter(org.id, org.organisation_code, settings.audit_checkpoint_every)
    now = writer.clock.now()
    counts = {"program_versions": 0, "survey_versions": 0, "sources": 0}
    async with db.unit_of_work() as s:
        for p in manifest["programs"]:
            pid = await configuration.ensure_program(
                s, org.id, p["program_code"], p["market_code"], p["title"]
            )
            for v in p["versions"]:
                exists = await s.scalar(
                    select(ProgramVersion.id).where(
                        ProgramVersion.program_id == pid,
                        ProgramVersion.version_no == v["version_no"],
                    )
                )
                if exists is not None:
                    continue
                schema = json.loads((Path(specs) / v["input_schema"]).read_text())
                pv_id = await configuration.load_program_version(
                    s,
                    program_id=pid,
                    version_no=v["version_no"],
                    state=v["state"],
                    input_schema=schema,
                    test_only=v["test_only"],
                    manual_intake_allowed=v["manual_intake_allowed"],
                    specs_path=specs,
                    now=now,
                )
                await configuration.load_rule_version(
                    s,
                    program_version_id=pv_id,
                    version_no=1,
                    state="ACTIVE",
                    rule_document=v["rule"],
                    specs_path=specs,
                    now=now,
                )
                counts["program_versions"] += 1
        for sv in manifest["surveys"]:
            sid = await configuration.ensure_survey(s, org.id, sv["survey_code"], sv["market_code"])
            exists = await s.scalar(
                select(SurveyVersion.id).where(
                    SurveyVersion.survey_id == sid, SurveyVersion.version_no == sv["version_no"]
                )
            )
            if exists is None:
                await configuration.load_survey_placeholder(
                    s,
                    survey_id=sid,
                    version_no=sv["version_no"],
                    state=sv["state"],
                    title=sv["title"],
                    now=now,
                )
                counts["survey_versions"] += 1
        known = await configuration.program_markets(s, org.id)
        for src in manifest["sources"]:
            if await sources.get_by_code(s, org.id, src["source_code"]) is not None:
                continue
            client = src["machine_client_id"]
            await sources.register(
                s,
                organisation_id=org.id,
                cmd=sources.RegisterCommand(
                    source_code=src["source_code"],
                    source_type=src["source_type"],
                    is_synthetic=True,
                    identity_issuer=settings.auth_issuer if client else None,
                    identity_client_id=client,
                    grants=tuple((g[0], g[1]) for g in src["grants"]),
                    reason_code="SYNTHETIC_TEST_SETUP",
                ),
                actor=SYSTEM,
                trusted_issuer=settings.auth_issuer,
                staff_clients=settings.auth_staff_clients,
                known_programs=known,
                writer=writer,
                now=now,
            )
            counts["sources"] += 1
    return counts

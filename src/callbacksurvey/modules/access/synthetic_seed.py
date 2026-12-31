"""Synthetic seed (local/test only): personas match tools/synthetic_issuer/personas.json."""

from __future__ import annotations

from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.modules.access.scope import Scope
from callbacksurvey.modules.access.service import (
    Actor,
    CreateCommand,
    active_assignments,
    create_assignment,
    load_catalogue,
)
from callbacksurvey.modules.audit.writer import AuditWriter
from callbacksurvey.modules.identity.principals import upsert_principal
from callbacksurvey.modules.organisation.bootstrap import bootstrap_organisation

SG = ("SG",)
# (principal_type, principal_ref, role_code, market_codes)
SEED: tuple[tuple[str, str, str, tuple[str, ...] | None], ...] = (
    ("USER", "synthetic:platform-admin", "PLATFORM_ADMIN", None),
    ("USER", "synthetic:auditor", "AUDITOR", None),
    ("GROUP", "synthetic-auditors", "AUDITOR", None),
    ("USER", "synthetic:maker", "SURVEY_MAKER", SG),
    ("USER", "synthetic:checker", "SURVEY_CHECKER", SG),
    ("USER", "synthetic:reviewer", "COMPLIANCE_REVIEWER", SG),
    ("USER", "synthetic:supervisor", "SUPERVISOR", None),
    ("USER", "synthetic:ops", "OPERATIONS_OFFICER", SG),
)
SYSTEM = Actor(actor_ref="system:seed", subject=None, groups=())


class SeedRefusedError(RuntimeError):
    pass


async def seed_synthetic(db: Database, settings: Settings) -> int:
    if not settings.synthetic_allowed:
        raise SeedRefusedError("synthetic seed is permitted only when APP_ENV is local or test")
    org = await bootstrap_organisation(db, settings, "Synthetic organisation")
    writer = AuditWriter(org.id, org.organisation_code, settings.audit_checkpoint_every)
    created = 0
    async with db.session() as s:
        grants = (await load_catalogue(s)).index
    now_clock = writer.clock
    for ptype, ref, role, markets in SEED:
        async with db.unit_of_work() as s:
            pid = await upsert_principal(s, org.id, ptype, ref)
            existing = await active_assignments(s, [pid], org.organisation_code, now_clock.now())
            if any(a.role_code == role for a in existing):
                continue
            await create_assignment(
                s,
                organisation_id=org.id,
                organisation_code=org.organisation_code,
                actor=SYSTEM,
                cmd=CreateCommand(
                    ptype,
                    ref,
                    role,
                    Scope(org.organisation_code, markets),
                    "synthetic seed (local/test only)",
                    None,
                ),
                grants=grants,
                writer=writer,
                now=now_clock.now(),
            )
            created += 1
    for ptype, ref in (
        ("USER", "synthetic:no-roles"),
        ("USER", "synthetic:sentinel"),
        ("USER", "synthetic:group-auditor"),
    ):
        async with db.unit_of_work() as s:
            await upsert_principal(s, org.id, ptype, ref)
    return created

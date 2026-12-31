"""Organisation + audit chain genesis bootstrap (idempotent)."""

from __future__ import annotations

from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.modules.audit.service import ensure_chain
from callbacksurvey.modules.audit.writer import AuditEntry, AuditWriter
from callbacksurvey.modules.organisation.models import Organisation
from callbacksurvey.modules.organisation.service import ensure_organisation, get_by_code


async def bootstrap_organisation(db: Database, settings: Settings, name: str) -> Organisation:
    async with db.unit_of_work() as session:
        existed = await get_by_code(session, settings.organisation_code) is not None
        org = await ensure_organisation(session, settings.organisation_code, name)
        await ensure_chain(session, org.id, org.organisation_code)
        if not existed:
            writer = AuditWriter(org.id, org.organisation_code, settings.audit_checkpoint_every)
            await writer.append(
                session,
                AuditEntry(
                    action="organisation.bootstrapped",
                    outcome="SUCCEEDED",
                    actor_type="SYSTEM",
                    actor_ref="system:bootstrap",
                    entity_type="organisation",
                    entity_ref=str(org.id),
                    details={"organisation_code": org.organisation_code},
                ),
            )
        return org

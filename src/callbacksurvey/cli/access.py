"""`callbacksurvey access bootstrap-admin` (P-04): first PLATFORM_ADMIN only."""

from __future__ import annotations

import typer

from callbacksurvey.cli.runtime import run_with_db
from callbacksurvey.core.clock import SystemClock
from callbacksurvey.core.db import Database
from callbacksurvey.modules.access.scope import Scope
from callbacksurvey.modules.access.service import (
    Actor,
    CreateCommand,
    count_active_admins,
    create_assignment,
    load_catalogue,
)
from callbacksurvey.modules.audit.writer import AuditWriter
from callbacksurvey.modules.organisation.service import get_by_code

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command("bootstrap-admin")
def bootstrap_admin(
    principal_ref: str = typer.Option(..., help="IdP subject of the first administrator"),
    reason: str = typer.Option(..., help="Reason recorded with the assignment"),
) -> None:
    from callbacksurvey.cli.__main__ import _settings_or_exit

    settings = _settings_or_exit()

    async def _run(db: Database) -> str:
        now = SystemClock().now()
        async with db.unit_of_work() as s:
            org = await get_by_code(s, settings.organisation_code)
            if org is None:
                return "refused: organisation not bootstrapped (run `callbacksurvey org bootstrap`)"
            if await count_active_admins(s, now) > 0:
                return "refused: an active PLATFORM_ADMIN already exists"
            grants = (await load_catalogue(s)).index
            writer = AuditWriter(org.id, org.organisation_code, settings.audit_checkpoint_every)
            await create_assignment(
                s,
                organisation_id=org.id,
                organisation_code=org.organisation_code,
                actor=Actor("system:bootstrap-admin", None, ()),
                cmd=CreateCommand(
                    "USER",
                    principal_ref,
                    "PLATFORM_ADMIN",
                    Scope(org.organisation_code),
                    reason,
                    None,
                ),
                grants=grants,
                writer=writer,
                now=now,
                bootstrap=True,
            )
        return "first PLATFORM_ADMIN assigned (audited)"

    message = run_with_db(settings, _run)
    typer.echo(message)
    raise typer.Exit(0 if message.startswith("first") else 2)

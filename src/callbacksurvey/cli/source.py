"""`callbacksurvey source register` — controlled local/test registration of synthetic sources
(access-control-model.md §8.8). Audited as SYSTEM; no secrets are stored."""

from __future__ import annotations

from typing import Annotated

import typer

from callbacksurvey.cli.runtime import run_with_db
from callbacksurvey.core.db import Database
from callbacksurvey.modules.audit.writer import AuditWriter
from callbacksurvey.modules.configuration import service as configuration
from callbacksurvey.modules.organisation.service import get_by_code
from callbacksurvey.modules.sources import service as sources

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command("register")
def register(
    code: Annotated[str, typer.Option(help="Source code, e.g. SYNTH_SOURCE_X")],
    source_type: Annotated[str, typer.Option("--type", help="API or MANUAL")] = "API",
    client_id: Annotated[str | None, typer.Option(help="Machine client id (API sources)")] = None,
    grant: Annotated[
        list[str] | None, typer.Option(help="PROGRAM_CODE/MARKET (repeatable)")
    ] = None,
) -> None:
    from callbacksurvey.cli.__main__ import _settings_or_exit

    settings = _settings_or_exit()
    if not settings.synthetic_allowed:
        typer.echo(
            "refused: CLI registration is permitted only for synthetic sources in local/test"
        )
        raise typer.Exit(2)
    grants = tuple(tuple(g.split("/", 1)) for g in (grant or []))
    if any(len(g) != 2 for g in grants):
        typer.echo("refused: --grant must be PROGRAM_CODE/MARKET")
        raise typer.Exit(2)

    async def _run(db: Database) -> str:
        async with db.unit_of_work() as s:
            org = await get_by_code(s, settings.organisation_code)
            if org is None:
                raise typer.Exit(2)
            writer = AuditWriter(org.id, org.organisation_code, settings.audit_checkpoint_every)
            record = await sources.register(
                s,
                organisation_id=org.id,
                cmd=sources.RegisterCommand(
                    source_code=code,
                    source_type=source_type,
                    is_synthetic=True,
                    identity_issuer=settings.auth_issuer if client_id else None,
                    identity_client_id=client_id,
                    grants=tuple((g[0], g[1]) for g in grants),
                    reason_code="SYNTHETIC_TEST_SETUP",
                ),
                actor=sources.Actor("SYSTEM", "system:cli"),
                trusted_issuer=settings.auth_issuer,
                staff_clients=settings.auth_staff_clients,
                known_programs=await configuration.program_markets(s, org.id),
                writer=writer,
                now=writer.clock.now(),
            )
            return str(record.id)

    typer.echo(f"source registered: {code} ({run_with_db(settings, _run)})")

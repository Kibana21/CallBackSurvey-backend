"""`callbacksurvey audit verify|checkpoint` (audit-integrity.md §5-6)."""

from __future__ import annotations

import json

import typer

from callbacksurvey.cli.runtime import run_with_db
from callbacksurvey.core.clock import SystemClock
from callbacksurvey.core.db import Database
from callbacksurvey.modules.audit.service import (
    VerificationResult,
    create_checkpoint,
    verify_chain,
)
from callbacksurvey.modules.audit.writer import AuditEntry, AuditWriter, chain_id_for
from callbacksurvey.modules.organisation.service import get_by_code

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command("verify")
def verify(
    from_sequence: int | None = typer.Option(None, "--from"),
    to_sequence: int | None = typer.Option(None, "--to"),
) -> None:
    from callbacksurvey.cli.__main__ import _settings_or_exit

    settings = _settings_or_exit()

    async def _run(db: Database) -> VerificationResult:
        chain = chain_id_for(settings.organisation_code)
        async with db.session() as s:
            result = await verify_chain(s, chain, from_sequence, to_sequence, SystemClock().now())
        async with db.unit_of_work() as s:
            org = await get_by_code(s, settings.organisation_code)
            if org is not None:
                await AuditWriter(org.id, org.organisation_code).append(
                    s,
                    AuditEntry(
                        action="audit.verified",
                        outcome="SUCCEEDED",
                        actor_type="SYSTEM",
                        actor_ref="system:cli",
                        details={
                            "verification_id": str(result.verification_id),
                            "chain_id": chain,
                            "status": result.status,
                            "from_sequence": result.from_sequence,
                            "to_sequence": result.to_sequence,
                            "checked_count": result.checked_count,
                            "first_broken_sequence": result.first_broken_sequence,
                            "failure_reason": result.failure_reason,
                        },
                    ),
                )
        return result

    result = run_with_db(settings, _run)
    typer.echo(
        json.dumps(
            {
                "status": result.status,
                "checked_count": result.checked_count,
                "first_broken_sequence": result.first_broken_sequence,
                "failure_reason": result.failure_reason,
            }
        )
    )
    raise typer.Exit(0 if result.status == "VALID" else 3)


@app.command("checkpoint")
def checkpoint() -> None:
    from callbacksurvey.cli.__main__ import _settings_or_exit

    settings = _settings_or_exit()

    async def _run(db: Database) -> int | None:
        async with db.unit_of_work() as s:
            cp = await create_checkpoint(s, chain_id_for(settings.organisation_code))
            return cp.sequence if cp else None

    seq = run_with_db(settings, _run)
    typer.echo(f"checkpoint at sequence {seq}" if seq else "no events to checkpoint")

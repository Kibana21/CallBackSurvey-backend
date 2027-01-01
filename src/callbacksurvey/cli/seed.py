"""`callbacksurvey seed synthetic` (local/test only)."""

from __future__ import annotations

import typer

from callbacksurvey.cli.runtime import run_with_db
from callbacksurvey.core.db import Database
from callbacksurvey.modules.access.synthetic_seed import SeedRefusedError, seed_synthetic
from callbacksurvey.modules.configuration.synthetic_seed import (
    SeedRefusedError as Cp02SeedRefusedError,
)
from callbacksurvey.modules.configuration.synthetic_seed import seed_cp02
from callbacksurvey.modules.organisation.service import get_by_code as get_org_by_code
from callbacksurvey.modules.surveys.synthetic_seed import (
    SeedRefusedError as Cp03SeedRefusedError,
)
from callbacksurvey.modules.surveys.synthetic_seed import seed_cp03

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command("synthetic")
def synthetic() -> None:
    """Load the synthetic fixtures into the development schema.

    Owner rule (CP-03 Milestone 3 closure): a fixture never replaces, discards, retires or
    overwrites a draft or other configuration a person authored. Where existing data is in the
    way, this command reports the conflict and stops that operation; there is no option to
    override it here. Automated fixture setup uses the isolated test schema."""
    from callbacksurvey.cli.__main__ import _settings_or_exit

    settings = _settings_or_exit()
    if not settings.synthetic_allowed:
        typer.echo("refused: synthetic seed is permitted only when APP_ENV is local or test")
        raise typer.Exit(2)

    async def _both(db: Database) -> tuple[int, dict[str, int], dict[str, int]]:
        n = await seed_synthetic(db, settings)
        async with db.session() as s:
            org = await get_org_by_code(s, settings.organisation_code)
        assert org is not None  # noqa: S101 - bootstrapped by seed_synthetic
        cp02 = await seed_cp02(db, settings, org)
        # CP-03 fixture set: loaded through the authoring and lifecycle services (see its module).
        return (
            n,
            cp02,
            await seed_cp03(db, settings, org, selection=True),
        )

    try:
        n, cp02, cp03 = run_with_db(settings, _both)
    except (SeedRefusedError, Cp02SeedRefusedError, Cp03SeedRefusedError) as exc:
        typer.echo(f"refused: {exc}")
        raise typer.Exit(2) from None
    typer.echo(
        f"synthetic seed applied ({n} new assignments; "
        f"{cp02['program_versions']} program versions, {cp02['survey_versions']} survey versions, "
        f"{cp02['sources']} sources; CP-03 fixtures: "
        f"{cp03['program_versions_published']} seeded program versions published, "
        f"{cp03['profiles']} conversation styles, {cp03['modules']} library modules, "
        f"{cp03['surveys']} surveys, {cp03['revised']} corrected fixtures published as new "
        f"versions, {cp03['rule_sets']} survey selection rule sets, "
        f"{cp03['drafts_set_aside']} drafts set aside)"
    )

"""`callbacksurvey seed synthetic` (local/test only)."""

from __future__ import annotations

import typer

from callbacksurvey.cli.runtime import run_with_db
from callbacksurvey.modules.access.synthetic_seed import SeedRefusedError, seed_synthetic

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command("synthetic")
def synthetic() -> None:
    from callbacksurvey.cli.__main__ import _settings_or_exit

    settings = _settings_or_exit()
    if not settings.synthetic_allowed:
        typer.echo("refused: synthetic seed is permitted only when APP_ENV is local or test")
        raise typer.Exit(2)
    try:
        n = run_with_db(settings, lambda db: seed_synthetic(db, settings))
    except SeedRefusedError as exc:
        typer.echo(f"refused: {exc}")
        raise typer.Exit(2) from None
    typer.echo(f"synthetic seed applied ({n} new assignments)")

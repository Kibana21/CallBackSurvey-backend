"""`callbacksurvey org bootstrap`: create the single organisation and its audit chain."""

from __future__ import annotations

import typer

from callbacksurvey.cli.runtime import run_with_db
from callbacksurvey.modules.organisation.bootstrap import bootstrap_organisation

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command("bootstrap")
def bootstrap(name: str = typer.Option(..., help="Organisation display name")) -> None:
    from callbacksurvey.cli.__main__ import _settings_or_exit

    settings = _settings_or_exit()
    org = run_with_db(settings, lambda db: bootstrap_organisation(db, settings, name))
    typer.echo(f"organisation ready: {org.organisation_code}")

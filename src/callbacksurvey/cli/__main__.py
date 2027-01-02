"""Operator and developer CLI: `callbacksurvey <command>`."""

from __future__ import annotations

import json
import sys

import typer

from callbacksurvey.core.config import (
    ConfigurationError,
    Settings,
    api_runtime_errors,
    load_settings,
)

app = typer.Typer(no_args_is_help=True, add_completion=False)
EX_CONFIG = 78


def _reject(fields: list[str]) -> typer.Exit:
    # Safe: field names and error types only; never values (AC-F001-011, AC-F002-027).
    sys.stderr.write(
        json.dumps({"event": "system.config_rejected", "code": "CONFIG_INVALID", "fields": fields})
        + "\n"
    )
    return typer.Exit(EX_CONFIG)


def _settings_or_exit() -> Settings:
    try:
        return load_settings()
    except ConfigurationError as exc:
        raise _reject(exc.fields) from None


@app.command()
def serve() -> None:
    """Validate configuration, then start the API (127.0.0.1 by default)."""
    settings = _settings_or_exit()
    runtime = api_runtime_errors(settings)
    if runtime:
        raise _reject(runtime)
    import uvicorn

    from callbacksurvey.main import create_app

    uvicorn.run(
        create_app(settings),
        host=settings.api_host,
        port=settings.api_port,
        log_config=None,
        access_log=False,
    )


@app.command("check-config")
def check_config() -> None:
    """Validate configuration only (exit 0 if valid)."""
    _settings_or_exit()
    typer.echo("configuration valid")


def _register() -> None:
    from callbacksurvey.cli import access as access_cli
    from callbacksurvey.cli import audit as audit_cli
    from callbacksurvey.cli import db as db_cli
    from callbacksurvey.cli import org as org_cli
    from callbacksurvey.cli import seed as seed_cli
    from callbacksurvey.cli import source as source_cli
    from callbacksurvey.cli import testdb as testdb_cli
    from callbacksurvey.cli import workflow as workflow_cli

    app.add_typer(db_cli.app, name="db")
    app.add_typer(org_cli.app, name="org")
    app.add_typer(audit_cli.app, name="audit")
    app.add_typer(access_cli.app, name="access")
    app.add_typer(seed_cli.app, name="seed")
    app.add_typer(source_cli.app, name="source")
    app.add_typer(testdb_cli.app, name="test-db")
    app.add_typer(workflow_cli.app, name="workflow")


def main() -> None:
    _register()
    app()


if __name__ == "__main__":
    main()

"""`callbacksurvey db check`: read-only connectivity report (no credentials printed)."""

from __future__ import annotations

import typer
from sqlalchemy import create_engine, pool, text

from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import connect_args
from callbacksurvey.core.dbtarget import (
    IDENTITY_SQL,
    DatabaseTargetError,
    check_identity,
    resolve_database_target,
)

app = typer.Typer(no_args_is_help=True, add_completion=False)


def _report(label: str, settings: Settings, test_mode: bool) -> bool:
    try:
        target = resolve_database_target(
            settings.app_database_url.get_secret_value(), test_mode=test_mode
        )
    except DatabaseTargetError as exc:
        typer.echo(f"{label}: refused ({exc})")
        return False
    engine = create_engine(target.url, poolclass=pool.NullPool, connect_args=connect_args(target))
    try:
        with engine.connect() as conn:
            row = conn.execute(IDENTITY_SQL).one()
            version = conn.execute(text("SHOW server_version")).scalar_one()
            check_identity(row, target)
            typer.echo(f"{label}: ok database={row[0]} schema={row[1]} server_version={version}")
            return True
    except DatabaseTargetError as exc:
        typer.echo(f"{label}: refused ({exc})")
    except Exception as exc:
        typer.echo(f"{label}: unavailable ({type(exc).__name__})")
    finally:
        engine.dispose()
    return False


@app.command("check")
def check() -> None:
    """Report dev and test database identity and server version (read-only)."""
    from callbacksurvey.cli.__main__ import _settings_or_exit

    settings = _settings_or_exit()
    dev_ok = _report("development", settings, test_mode=False)
    test_ok = _report("test", settings, test_mode=True)
    raise typer.Exit(0 if dev_ok and test_ok else 1)

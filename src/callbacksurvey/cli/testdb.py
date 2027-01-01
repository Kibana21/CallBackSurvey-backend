"""`callbacksurvey test-db prepare-e2e`: guarded migrate + cleanup + seed in callbacksurvey_test."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import typer

from callbacksurvey.cli.runtime import run_with_db
from callbacksurvey.core.db import Database
from callbacksurvey.core.dbtarget import require_test_target
from callbacksurvey.core.testdb_ops import controlled_cleanup
from callbacksurvey.modules.access.synthetic_seed import seed_synthetic
from callbacksurvey.modules.configuration.synthetic_seed import seed_cp02
from callbacksurvey.modules.organisation.service import get_by_code
from callbacksurvey.modules.surveys.synthetic_seed import (
    SeedRefusedError,
    load_manifest,
    seed_cp03,
)

app = typer.Typer(no_args_is_help=True, add_completion=False)
ROOT = Path(__file__).resolve().parents[3]


@app.command("prepare-e2e")
def prepare_e2e() -> None:
    from callbacksurvey.cli.__main__ import _settings_or_exit

    settings = _settings_or_exit()
    if settings.app_env != "test":
        typer.echo("refused: APP_ENV must be test")
        raise typer.Exit(2)

    async def _verify(db: Database) -> None:
        require_test_target(db.target)

    run_with_db(settings, _verify)
    up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if up.returncode != 0:
        typer.echo("alembic upgrade failed:\n" + up.stderr[-1500:])
        raise typer.Exit(1)

    async def _prepare(db: Database) -> int:
        engine = db.engine
        assert engine is not None  # noqa: S101
        async with engine.connect() as conn:
            await controlled_cleanup(conn, db.target)
        n = await seed_synthetic(db, settings)
        async with db.session() as s:
            org = await get_by_code(s, settings.organisation_code)
        assert org is not None  # noqa: S101 - bootstrapped by seed_synthetic
        await seed_cp02(db, settings, org)  # CP-02 synthetic configuration and sources
        # CP-03 fixture set (modules, styles, surveys). The seeded approved program version is
        # left for the browser journey that publishes it through the interface.
        manifest = {**load_manifest(), "publish_seeded_approved_program_versions": []}
        await seed_cp03(db, settings, org, manifest)
        return n

    n = run_with_db(settings, _prepare)
    typer.echo(f"callbacksurvey_test prepared for e2e ({n} seed assignments)")


@app.command("load-selection")
def load_selection() -> None:
    """Load the Milestone 3 survey selection fixture set into the test schema (browser tests).

    It runs after the earlier browser journeys, which publish a program version themselves, and
    goes through the same lifecycle services as everything else. Drafts and undecided
    submissions those journeys left behind are set aside with the ordinary Discard, Cancel
    submission and Retire commands. Test schema only."""
    from callbacksurvey.cli.__main__ import _settings_or_exit

    settings = _settings_or_exit()
    if settings.app_env != "test":
        typer.echo("refused: APP_ENV must be test")
        raise typer.Exit(2)

    async def _load(db: Database) -> dict[str, int]:
        require_test_target(db.target)
        async with db.session() as s:
            org = await get_by_code(s, settings.organisation_code)
        assert org is not None  # noqa: S101 - prepared by prepare-e2e
        return await seed_cp03(
            db, settings, org, selection=True, replace_drafts=True, clear_candidates=True
        )

    try:
        counts = run_with_db(settings, _load)
    except SeedRefusedError as exc:
        typer.echo(f"refused: {exc}")
        raise typer.Exit(2) from None
    typer.echo(f"selection fixtures loaded: {counts}")

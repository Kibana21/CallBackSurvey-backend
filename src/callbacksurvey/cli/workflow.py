"""`callbacksurvey workflow`: read the complete conversation workflow of a survey version.

Developer command for local and test environments only (synthetic configuration). Read-only:
it compiles in memory and stores nothing. No model is called and nothing is sent anywhere. Token
counts are estimates (characters / 4).

    callbacksurvey workflow list
    callbacksurvey workflow show SURVEY_CODE                          # canonical JSON
    callbacksurvey workflow show SURVEY_CODE --view outline           # business-readable flow
    callbacksurvey workflow show SURVEY_CODE --view provider --mode FULL_WORKFLOW
    callbacksurvey workflow show SURVEY_CODE --view provider --mode HYBRID \\
        --release verified --format prompt
    callbacksurvey workflow sizes                                      # size comparison

`--view canonical` is the backend's internal workflow (never given to a model).
`--view provider` is the provider-safe context of a delivery mode for no particular customer.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import typer
from sqlalchemy import select

from callbacksurvey.core.clock import SystemClock
from callbacksurvey.core.db import Database
from callbacksurvey.modules.configuration.models import ProgramVersion, Survey, SurveyVersion
from callbacksurvey.modules.conversation import interface
from callbacksurvey.modules.organisation.service import get_by_code

app = typer.Typer(no_args_is_help=True, add_completion=False)
VIEWS = ("canonical", "provider", "outline")
RELEASES = {"before": "before_verification", "verified": "verified"}


def _settings() -> Any:
    from callbacksurvey.cli.__main__ import _settings_or_exit

    settings = _settings_or_exit()
    if str(getattr(settings.app_env, "value", settings.app_env)) not in ("local", "test"):
        typer.echo("refused: this command is for local and test environments only", err=True)
        raise typer.Exit(2)
    return settings


async def _versions(db: Database, settings: Any) -> list[tuple[Survey, SurveyVersion]]:
    async with db.session() as s:
        org = await get_by_code(s, settings.organisation_code)
        if org is None:
            return []
        rows = await s.execute(
            select(Survey, SurveyVersion)
            .join(SurveyVersion, SurveyVersion.survey_id == Survey.id)
            .where(Survey.organisation_id == org.id)
            .order_by(Survey.survey_code, SurveyVersion.version_no)
        )
        return [(a, b) for a, b in rows]


async def _documents(db: Database, settings: Any, code: str, version: int | None) -> dict[str, Any]:
    """Every representation of one survey version. Nothing is committed."""
    async with db.session() as s:
        org = await get_by_code(s, settings.organisation_code)
        if org is None:
            raise typer.BadParameter("the organisation is not set up in this database")
        query = (
            select(SurveyVersion)
            .join(Survey, Survey.id == SurveyVersion.survey_id)
            .where(Survey.organisation_id == org.id, Survey.survey_code == code)
        )
        query = (
            query.where(SurveyVersion.version_no == version)
            if version is not None
            else query.where(SurveyVersion.state == "ACTIVE")
        )
        found = (await s.execute(query)).scalar_one_or_none()
        if found is None:
            raise typer.BadParameter(f"no such survey version: {code} (see `workflow list`)")
        stored = await interface.workflow_snapshot(
            s,
            org.id,
            found.id,
            now=SystemClock().now(),
            specs_path=settings.callbacksurvey_specs_path,
        )
        program_version = await s.get(ProgramVersion, stored.program_version_id)
        assert program_version is not None  # noqa: S101 - foreign key
        documents = interface.workflow_documents(
            stored.document, program_version.input_schema, program_version.program_document
        )
        await s.rollback()  # read-only: the compiled row is not kept by this command
        return documents


def _loader(settings: Any, code: str, version: int) -> Any:
    async def load(db: Database) -> dict[str, Any]:
        return await _documents(db, settings, code, version)

    return load


@app.command("list")
def list_versions() -> None:
    """Survey versions whose workflow can be shown."""
    from callbacksurvey.cli.runtime import run_with_db

    settings = _settings()
    for survey, version in run_with_db(settings, lambda db: _versions(db, settings)):
        typer.echo(
            f"{survey.survey_code:<20} v{version.version_no:<3} {version.state:<18} {version.title}"
        )


@app.command("show")
def show(
    survey_code: Annotated[str, typer.Argument(help="Survey code, as shown by `workflow list`")],
    version: Annotated[int | None, typer.Option(help="Version number (default: live)")] = None,
    view: Annotated[str, typer.Option(help="canonical | provider | outline")] = "canonical",
    mode: Annotated[
        str, typer.Option(help="STEP_BY_STEP | FULL_WORKFLOW | HYBRID")
    ] = "FULL_WORKFLOW",
    release: Annotated[str, typer.Option(help="before | verified")] = "before",
    output: Annotated[str, typer.Option("--format", help="json | prompt")] = "json",
    out: Annotated[Path | None, typer.Option(help="Write to this file instead")] = None,
) -> None:
    """The complete workflow of a survey version, in the chosen representation."""
    from callbacksurvey.cli.runtime import run_with_db

    if view not in VIEWS or mode not in interface.MODES or release not in RELEASES:
        raise typer.BadParameter("unknown view, mode or release")
    if output not in ("json", "prompt"):
        raise typer.BadParameter("format is json or prompt")
    settings = _settings()
    documents = run_with_db(settings, lambda db: _documents(db, settings, survey_code, version))
    if view == "canonical":
        text = json.dumps(documents["canonical"]["snapshot"], indent=2, ensure_ascii=False)
    elif view == "outline":
        text = (
            documents["outline_text"]
            if output == "prompt"
            else json.dumps(documents["outline"], indent=2, ensure_ascii=False)
        )
    else:
        entry = documents["provider"][mode][RELEASES[release]]
        text = (
            entry["prompt"]
            if output == "prompt"
            else json.dumps(entry["json"], indent=2, ensure_ascii=False)
        )
    if out is not None:
        out.write_text(text if text.endswith("\n") else text + "\n")
        typer.echo(f"written: {out} ({len(text)} characters)")
    else:
        typer.echo(text)


@app.command("sizes")
def sizes() -> None:
    """Context sizes of every live survey, per mode. Token figures are ESTIMATES."""
    from callbacksurvey.cli.runtime import run_with_db

    settings = _settings()
    live = [
        (s.survey_code, v.version_no)
        for s, v in run_with_db(settings, lambda db: _versions(db, settings))
        if v.state == "ACTIVE"
    ]
    typer.echo("Characters / estimated tokens (characters / 4; no model tokenizer is used)")
    typer.echo(f"{'survey':<20} {'canonical':>14} " + " ".join(f"{m:>22}" for m in interface.MODES))
    for code, version in live:
        try:
            documents = run_with_db(settings, _loader(settings, code, version))
        except Exception as exc:
            typer.echo(f"{code:<20} not available ({type(exc).__name__})")
            continue
        row = f"{code:<20} {documents['canonical']['size']['characters']:>14}"
        for m in interface.MODES:
            size = documents["provider"][m]["verified"]["size"]["json"]
            row += f" {size['characters']:>13} /{size['approx_tokens']:>6}"
        typer.echo(row)

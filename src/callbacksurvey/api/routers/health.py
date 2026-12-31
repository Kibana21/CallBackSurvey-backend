"""Liveness and readiness (FR-SEC-004, AC-F001-013). No infrastructure detail is returned."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from callbacksurvey.core.db import Database
from callbacksurvey.modules.organisation.service import get_by_code

router = APIRouter()
READINESS_TIMEOUT_SECONDS = 1.5


@router.get("/health/live")
async def live() -> dict[str, object]:
    return {"status": "ok", "checks": {}}


async def _probe(db: Database, org_code: str) -> dict[str, str]:
    checks = {"database": "unavailable", "organisation": "skipped"}
    async with db.session() as session:
        await session.execute(text("SELECT 1"))
        checks["database"] = "ok"
        org = await get_by_code(session, org_code)
        checks["organisation"] = "ok" if org is not None and org.active else "unavailable"
    return checks


@router.get("/health/ready")
async def ready(request: Request) -> JSONResponse:
    db: Database | None = getattr(request.app.state, "db", None)
    checks = {"database": "unavailable", "organisation": "skipped"}
    if db is not None:
        try:
            checks = await asyncio.wait_for(
                _probe(db, request.app.state.settings.organisation_code),
                timeout=READINESS_TIMEOUT_SECONDS,
            )
        except Exception:
            checks = {"database": "unavailable", "organisation": "skipped"}
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse(
        {"status": "ok" if ok else "unavailable", "checks": checks}, status_code=200 if ok else 503
    )

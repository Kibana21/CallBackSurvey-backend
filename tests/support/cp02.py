"""CP-02 test support: sources A/B/OFF, persona tokens, example payloads, test-only factories.

The attempt/case factory below is the ONLY writer of `call_attempts` and of post-intake case
states in CP-02 (D-05). It lives under tests/ and is never imported by src/.
"""

from __future__ import annotations

import copy
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database
from callbacksurvey.modules.access.synthetic_seed import seed_synthetic
from callbacksurvey.modules.audit.writer import AuditWriter
from callbacksurvey.modules.cases.models import CallAttempt, CallbackCase
from callbacksurvey.modules.configuration import service as configuration
from callbacksurvey.modules.organisation.service import get_by_code
from callbacksurvey.modules.sources import service as sources
from tests.support import tokens

SPECS = Path(__file__).resolve().parents[3] / "CallBackSurvey-specs"
EXAMPLES = SPECS / "04-contracts" / "examples" / "cp02"
PROGRAM_SCHEMAS = SPECS / "04-contracts" / "program-schemas"
CLIENT_A, CLIENT_B, CLIENT_OFF = "synth-client-a", "synth-client-b", "synth-client-off"
BOTH = (("POST_SALE_VERIFICATION", "SG"), ("SERVICE_FOLLOW_UP", "SG"))
SENTINEL = "SENTINEL-7f3c"


def example(name: str) -> dict[str, Any]:
    data = json.loads((EXAMPLES / name).read_text())
    assert isinstance(data, dict)
    return data


def insurance(ref: str = "SYN-REQ-000001") -> dict[str, Any]:
    body = copy.deepcopy(example("01-insurance-submit.request.json"))
    body["external_reference_id"] = ref
    return body


def follow_up(ref: str = "SFU-REQ-000001") -> dict[str, Any]:
    body = copy.deepcopy(example("06-generic-service-follow-up.request.json"))
    body["external_reference_id"] = ref
    return body


def schema(name: str) -> dict[str, Any]:
    data = json.loads((PROGRAM_SCHEMAS / f"{name}.input.schema.json").read_text())
    assert isinstance(data, dict)
    return data


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def source_a(scope: str = "callbacks.read callbacks.write") -> dict[str, str]:
    return auth(tokens.machine_token(CLIENT_A, scope))


def source_b() -> dict[str, str]:
    return auth(tokens.machine_token(CLIENT_B))


def staff(sub: str) -> dict[str, str]:
    return auth(tokens.mint(f"synthetic:{sub}"))


async def org_writer(db: Database, settings: Settings) -> tuple[uuid.UUID, AuditWriter]:
    async with db.session() as s:
        org = await get_by_code(s, settings.organisation_code)
    assert org is not None
    return org.id, AuditWriter(org.id, org.organisation_code, settings.audit_checkpoint_every)


async def register(
    db: Database,
    settings: Settings,
    code: str,
    client: str | None,
    *,
    grants: tuple[tuple[str, str], ...] = BOTH,
    synthetic: bool = True,
    active: bool = True,
) -> sources.SourceRecord:
    org_id, writer = await org_writer(db, settings)
    async with db.unit_of_work() as s:
        record = await sources.register(
            s,
            organisation_id=org_id,
            cmd=sources.RegisterCommand(
                source_code=code,
                source_type="API" if client else "MANUAL",
                is_synthetic=True,
                identity_issuer=settings.auth_issuer if client else None,
                identity_client_id=client,
                grants=grants,
                reason_code="SYNTHETIC_TEST_SETUP",
            ),
            actor=sources.Actor("SYSTEM", "system:test"),
            trusted_issuer=settings.auth_issuer,
            staff_clients=settings.auth_staff_clients,
            known_programs=await configuration.program_markets(s, org_id),
            writer=writer,
            now=datetime.now(UTC),
        )
        if not synthetic or not active:
            # Factory-only: non-synthetic/disabled fixtures for D-09 and AC-F002-003 checks.
            await s.execute(
                text("UPDATE source_systems SET is_synthetic = :syn, active = :act WHERE id = :id"),
                {"syn": synthetic, "act": active, "id": record.id},
            )
    return record


async def cp02_world(api: httpx.AsyncClient, database: Database) -> dict[str, sources.SourceRecord]:
    """Personas (CP-01 seed) + sources A, B, OFF on top of the seeded CP-02 configuration."""
    settings: Settings = api.app.state.settings  # type: ignore[attr-defined]
    await seed_synthetic(database, settings)
    return {
        "A": await register(database, settings, "SYNTH_SOURCE_A", CLIENT_A),
        "B": await register(database, settings, "SYNTH_SOURCE_B", CLIENT_B),
        "OFF": await register(database, settings, "SYNTH_SOURCE_OFF", CLIENT_OFF, active=False),
    }


async def counts(session: AsyncSession) -> dict[str, int]:
    out = {}
    for t in (
        "callback_requests",
        "callback_cases",
        "case_context_snapshots",
        "case_assignments",
        "case_events",
        "outbox_events",
        "audit_events",
    ):
        out[t] = int(await session.scalar(text(f"SELECT count(*) FROM {t}")) or 0)  # noqa: S608
    return out


async def row_counts(db: Database) -> dict[str, int]:
    async with db.session() as s:
        return await counts(s)


async def force_state(
    db: Database, case_id: uuid.UUID, status: str, *, live_attempt: bool = False
) -> None:
    """TEST-ONLY factory (D-05): put a case into a later state, optionally with a live attempt."""
    now = datetime.now(UTC)
    async with db.unit_of_work() as s:
        case = (
            await s.execute(select(CallbackCase).where(CallbackCase.id == case_id))
        ).scalar_one()
        case.status = status
        n = int(
            await s.scalar(
                text("SELECT count(*) FROM call_attempts WHERE case_id = :c"), {"c": case_id}
            )
            or 0
        )
        if live_attempt:
            s.add(
                CallAttempt(
                    id=uuid.uuid4(),
                    case_id=case_id,
                    attempt_no=n + 1,
                    status="CONNECTED",
                    channel="BROWSER",
                    technical_disposition=None,
                    conversation_disposition="NOT_STARTED",
                    started_at=now,
                    created_at=now,
                )
            )


async def add_ended_attempt(
    db: Database, case_id: uuid.UUID, status: str, disposition: str
) -> None:
    """TEST-ONLY factory: a terminal attempt (ENDED/FAILED) for AC-F003-005."""
    now = datetime.now(UTC)
    async with db.unit_of_work() as s:
        n = int(
            await s.scalar(
                text("SELECT count(*) FROM call_attempts WHERE case_id = :c"), {"c": case_id}
            )
            or 0
        )
        s.add(
            CallAttempt(
                id=uuid.uuid4(),
                case_id=case_id,
                attempt_no=n + 1,
                status=status,
                channel="BROWSER",
                technical_disposition=disposition,
                conversation_disposition="NOT_STARTED",
                started_at=now,
                ended_at=now,
                created_at=now,
            )
        )

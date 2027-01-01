"""Covers AC-F003-010 / TC-F003-010 (immutability triggers), AC-F002-021 / TC-F002-021 (a new
program structure needs no core-table change), AC-F002-024 / TC-F002-024 (loader refusals) and
AC-F002-026 / TC-F002-026 (no plaintext duplication of protected context)."""

from __future__ import annotations

import asyncio
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from callbacksurvey.core.db import Database
from callbacksurvey.modules.cases import service as cases
from callbacksurvey.modules.configuration import service as configuration
from callbacksurvey.modules.configuration.schema import ConfigSchemaInvalidError
from tests.support import cp02
from tests.support.cp02 import SPECS, follow_up, insurance, source_a

pytestmark = pytest.mark.db
INTAKE = "/api/v1/callback-requests"
BACKEND = Path(__file__).resolve().parents[3]
APPOINTMENT: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Appointment confirmation — synthetic",
    "type": "object",
    "properties": {
        "appointment": {
            "type": "object",
            "title": "Appointment",
            "properties": {
                "starts_at": {
                    "type": "string",
                    "title": "Starts at",
                    "format": "date-time",
                    "x-classification": "CONFIDENTIAL",
                },
                "location_code": {
                    "type": "string",
                    "title": "Location",
                    "pattern": "^[A-Z]{3}$",
                    "maxLength": 3,
                    "x-classification": "INTERNAL",
                },
            },
            "required": ["starts_at"],
            "additionalProperties": False,
        },
        "attendees": {
            "type": "array",
            "title": "Attendees",
            "maxItems": 5,
            "items": {
                "type": "object",
                "title": "Attendee",
                "properties": {
                    "display_name": {
                        "type": "string",
                        "title": "Name",
                        "maxLength": 60,
                        "x-classification": "PII",
                    },
                    "role": {
                        "type": "string",
                        "title": "Role",
                        "enum": ["PRIMARY", "GUEST"],
                        "x-classification": "CONFIDENTIAL",
                    },
                },
                "required": ["display_name"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["appointment"],
    "additionalProperties": False,
}


@pytest.fixture
async def world(api: httpx.AsyncClient, database: Database) -> dict[str, Any]:
    return await cp02.cp02_world(api, database)


async def _expect_trigger(database: Database, sql: str, params: dict[str, Any]) -> None:
    async with database.session() as s:
        with pytest.raises(DBAPIError) as exc:
            async with s.begin_nested():
                await s.execute(text(sql), params)
        message = str(exc.value)
        assert any(m in message for m in ("IMMUTABLE", "APPEND_ONLY", "CONFIG_VERSION_TRANSITION"))


async def test_immutability_triggers(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    r = await api.post(INTAKE, headers=source_a(), json=insurance())
    cid = r.json()["case_id"]
    statements = [
        ("UPDATE case_context_snapshots SET kek_id = 'x' WHERE case_id = :c", {"c": cid}),
        ("DELETE FROM case_context_snapshots WHERE case_id = :c", {"c": cid}),
        ("UPDATE case_assignments SET configuration_hash = 'x' WHERE case_id = :c", {"c": cid}),
        ("DELETE FROM case_assignments WHERE case_id = :c", {"c": cid}),
        ("UPDATE case_events SET event_type = 'X' WHERE case_id = :c", {"c": cid}),
        ("DELETE FROM case_events WHERE case_id = :c", {"c": cid}),
        ("UPDATE program_versions SET input_schema_hash = 'x' WHERE state = 'ACTIVE'", {}),
        ("DELETE FROM program_versions WHERE state = 'ACTIVE'", {}),
        ("UPDATE survey_versions SET title = 'x' WHERE state = 'ACTIVE'", {}),
        ("UPDATE assignment_rule_versions SET rule_document = '{}' WHERE state = 'ACTIVE'", {}),
        ("UPDATE program_versions SET state = 'DRAFT' WHERE state = 'ACTIVE'", {}),
    ]
    for sql, params in statements:
        await _expect_trigger(database, sql, params)
    async with database.session() as s:
        snap = await cases.snapshot(s, uuid.UUID(cid))
    doc = cases.decrypt_context(api.app.state.keyring, snap)  # type: ignore[attr-defined]
    assert doc["variables"] == insurance()["variables"]


async def test_new_program_structure_without_schema_change(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    async def snapshot_columns() -> tuple[list[Any], Any]:
        async with database.session() as s:
            cols = (
                await s.execute(
                    text(
                        "SELECT table_name, column_name, data_type FROM information_schema.columns "
                        "WHERE table_schema = current_schema() ORDER BY 1, 2"
                    )
                )
            ).all()
            version = await s.scalar(text("SELECT version_num FROM alembic_version"))
        return [tuple(c) for c in cols], version

    src_before = await asyncio.to_thread(_src_status)
    before = await snapshot_columns()
    settings = api.app.state.settings  # type: ignore[attr-defined]
    org_id, _ = await cp02.org_writer(database, settings)
    async with database.unit_of_work() as s:
        pid = await configuration.ensure_program(
            s, org_id, "APPOINTMENT_CONFIRMATION", "SG", "Appt"
        )
        pv = await configuration.load_program_version(
            s,
            program_id=pid,
            version_no=1,
            state="ACTIVE",
            input_schema=APPOINTMENT,
            test_only=True,
            manual_intake_allowed=False,
            specs_path=str(SPECS),
            now=datetime.now(UTC),
        )
        await configuration.load_rule_version(
            s,
            program_version_id=pv,
            version_no=1,
            state="ACTIVE",
            rule_document={"allowed_survey_codes": [], "default_survey_code": None},
            specs_path=str(SPECS),
            now=datetime.now(UTC),
        )
        await s.execute(
            text(
                "INSERT INTO source_program_grants (source_id, program_code, market_code, "
                "granted_by) VALUES (:s, 'APPOINTMENT_CONFIRMATION', 'SG', 'test')"
            ),
            {"s": world["A"].id},
        )
    body = {
        "external_reference_id": "APPT-1",
        "program_code": "APPOINTMENT_CONFIRMATION",
        "market_code": "SG",
        "variables": {
            "appointment": {"starts_at": "2027-01-05T10:00:00+08:00", "location_code": "ORC"},
            "attendees": [{"display_name": "Synthetic Guest", "role": "PRIMARY"}],
        },
    }
    r = await api.post(INTAKE, headers=source_a(), json=body)
    assert r.status_code == 201, r.text
    assert await snapshot_columns() == before
    src_after = await asyncio.to_thread(_src_status)
    assert src_after == src_before
    detail = await api.get(
        f"/api/v1/callback-cases/{r.json()['case_id']}", headers=cp02.staff("supervisor")
    )
    fields = {f["pointer"]: f for f in detail.json()["context_summary"]["fields"]}
    assert fields["/appointment/location_code"]["value"] == "ORC"
    assert fields["/attendees"]["masked"] is True


async def test_loader_refuses_invalid_documents(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    bad = dict(APPOINTMENT)
    bad["properties"] = {**APPOINTMENT["properties"], "x": {"$ref": "https://example.invalid/x"}}
    settings = api.app.state.settings  # type: ignore[attr-defined]
    org_id, _ = await cp02.org_writer(database, settings)
    async with database.session() as s:
        before = await s.scalar(text("SELECT count(*) FROM program_versions"))

    async def load() -> None:
        async with database.unit_of_work() as s:
            pid = await configuration.ensure_program(s, org_id, "BAD_PROGRAM", "SG", "Bad")
            await configuration.load_program_version(
                s,
                program_id=pid,
                version_no=1,
                state="ACTIVE",
                input_schema=bad,
                test_only=True,
                manual_intake_allowed=False,
                specs_path=str(SPECS),
                now=datetime.now(UTC),
            )

    with pytest.raises(ConfigSchemaInvalidError):
        await load()
    async with database.session() as s:
        assert await s.scalar(text("SELECT count(*) FROM program_versions")) == before


def _src_status() -> str:
    return subprocess.run(
        ["git", "status", "--porcelain", "src"],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        check=False,
    ).stdout


def _protected_values(body: dict[str, Any]) -> list[str]:
    out = [body["phone_number"]] if "phone_number" in body else []

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, str) and len(v) >= 4 and v not in {"SYN_DEC_FOLLOWUP"}:
            out.append(v)

    walk(body["variables"])
    return out


async def test_no_plaintext_duplication(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    bodies = [insurance(), follow_up()]
    for b in bodies:
        assert (await api.post(INTAKE, headers=source_a(), json=b)).status_code == 201
    tables = [
        "callback_requests",
        "callback_cases",
        "case_assignments",
        "case_events",
        "outbox_events",
        "audit_events",
        "source_systems",
        "source_program_grants",
    ]
    async with database.session() as s:
        dumps = [
            str(r[0])
            for t in tables
            for r in (await s.execute(text(f"SELECT row_to_json(x)::text FROM {t} x"))).all()  # noqa: S608
        ]
        dumps += [
            str(r[0])
            for r in (
                await s.execute(
                    text(
                        "SELECT json_build_object('m', masked_projection, 'k', kek_id, "
                        "'h', input_schema_hash)::text FROM case_context_snapshots"
                    )
                )
            ).all()
        ]
    blob = "\n".join(dumps)
    for b in bodies:
        for value in _protected_values(b):
            assert value not in blob, value
    assert "SYN_DEC_FOLLOWUP" in blob  # the INTERNAL leaf is the only clear context value

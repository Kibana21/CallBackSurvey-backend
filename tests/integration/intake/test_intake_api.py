"""Covers AC-F002-001..008, -010..012, -014..016, -020, -022, -023, -025, -028
/ TC-F002-001..008, -010..012, -014..016, -020, -022, -023, -025, -028."""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import rfc8785
from jsonschema import Draft202012Validator
from sqlalchemy import select, text

from callbacksurvey.core.db import Database
from callbacksurvey.modules.cases import service as cases
from callbacksurvey.modules.cases.models import CallbackCase
from callbacksurvey.modules.configuration import service as configuration
from callbacksurvey.modules.configuration.models import Program, ProgramVersion
from callbacksurvey.modules.intake.models import CallbackRequest
from tests.support import cp02, tokens
from tests.support.cp02 import SPECS, follow_up, insurance, source_a, source_b, staff

pytestmark = pytest.mark.db
URL = "/api/v1/callback-requests"
ENVELOPE = json.loads((SPECS / "04-contracts/event-schemas/domain-event.schema.json").read_text())
CP02_EVENTS = json.loads(
    (SPECS / "04-contracts/event-schemas/cp02-case-events.schema.json").read_text()
)


@pytest.fixture
async def world(api: httpx.AsyncClient, database: Database) -> dict[str, Any]:
    return await cp02.cp02_world(api, database)


async def _audit_count(database: Database, action: str) -> int:
    async with database.session() as s:
        return int(
            await s.scalar(
                text("SELECT count(*) FROM audit_events WHERE action = :a"), {"a": action}
            )
            or 0
        )


async def test_valid_request_creates_case_for_bound_source(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-001: source derived from the credential; receipt; audited as SOURCE."""
    r = await api.post(URL, headers=source_a(), json=insurance())
    assert r.status_code == 201, r.text
    body = r.json()
    assert set(body) == {"case_id", "external_reference_id", "status", "created_at"}
    assert body["status"] == "READY"
    async with database.session() as s:
        case = await s.get(CallbackCase, uuid.UUID(body["case_id"]))
        assert case is not None
        assert case.source_id == world["A"].id
        row = (
            await s.execute(
                text("SELECT actor_type FROM audit_events WHERE action = 'intake.request_accepted'")
            )
        ).one()
    assert row[0] == "SOURCE"


@pytest.mark.parametrize("field", ["source_id", "source_code"])
async def test_source_cannot_be_supplied(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any], field: str
) -> None:
    """AC-F002-002."""
    before = await cp02.row_counts(database)
    body = insurance() | {field: "SYNTH_SOURCE_B"}
    r = await api.post(URL, headers=source_a(), json=body)
    assert r.status_code == 422
    assert {"pointer": f"/{field}", "code": "unknown_field"} in r.json()["errors"]
    assert await cp02.row_counts(database) == before


async def test_denials_before_any_write(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-003 (a)-(g)."""
    settings = api.app.state.settings  # type: ignore[attr-defined]
    await cp02.register(
        database, settings, "SYNTH_SOURCE_NOGRANT", "synth-client-nogrant", grants=()
    )
    await cp02.register(
        database, settings, "SYNTH_SOURCE_REAL", "synth-client-real", synthetic=False
    )
    my = insurance() | {"market_code": "MY"}
    cases_: list[tuple[str, dict[str, str], dict[str, Any], int, str, int]] = [
        (
            "a_unbound",
            cp02.auth(tokens.machine_token("unbound-client")),
            insurance(),
            401,
            "AUTH_REQUIRED",
            0,
        ),
        (
            "b_disabled",
            cp02.auth(tokens.machine_token(cp02.CLIENT_OFF)),
            insurance(),
            403,
            "SOURCE_INACTIVE",
            1,
        ),
        (
            "c_not_granted",
            cp02.auth(tokens.machine_token("synth-client-nogrant")),
            insurance(),
            403,
            "PROGRAM_NOT_PERMITTED",
            1,
        ),
        ("d_wrong_market", source_a(), my, 403, "PROGRAM_NOT_PERMITTED", 1),
        ("e_staff_token", staff("ops"), insurance(), 403, "CREDENTIAL_TYPE_NOT_PERMITTED", 0),
        ("f_no_write_scope", source_a("callbacks.read"), insurance(), 403, "PERMISSION_DENIED", 1),
        (
            "g_real_to_test_only",
            cp02.auth(tokens.machine_token("synth-client-real")),
            insurance(),
            403,
            "PROGRAM_NOT_PERMITTED",
            1,
        ),
    ]
    for name, headers, body, status, code, denials in cases_:
        before = await cp02.row_counts(database)
        denied_before = await _audit_count(database, "access.denied")
        r = await api.post(URL, headers=headers, json=body)
        assert r.status_code == status, (name, r.text)
        assert r.json()["code"] == code, name
        after = await cp02.row_counts(database)
        assert {k: v for k, v in after.items() if k != "audit_events"} == {
            k: v for k, v in before.items() if k != "audit_events"
        }, name
        assert await _audit_count(database, "access.denied") - denied_before == denials, name


@pytest.mark.parametrize(
    ("mutate", "status", "pointer"),
    [
        (lambda b: b.pop("external_reference_id"), 422, "/external_reference_id"),
        (
            lambda b: b.update(external_reference_id="user@example.com"),
            422,
            "/external_reference_id",
        ),
        (lambda b: b.update(external_reference_id="has space"), 422, "/external_reference_id"),
        (lambda b: b.update(external_reference_id="X" * 129), 422, "/external_reference_id"),
        (lambda b: b.update(program_code="bad-code"), 422, "/program_code"),
        (lambda b: b.update(market_code="sgp"), 422, "/market_code"),
        (lambda b: b.update(phone_number="6580000001"), 422, "/phone_number"),
        (lambda b: b.update(unexpected=True), 422, "/unexpected"),
        (lambda b: b.update(variables={}), 422, "/variables"),
        (lambda b: b.update(variables={f"k{i}": i for i in range(101)}), 422, "/variables"),
        (lambda b: b.update(survey_code=None), 422, None),
    ],
)
async def test_envelope_defects(
    api: httpx.AsyncClient,
    database: Database,
    world: dict[str, Any],
    mutate: Any,
    status: int,
    pointer: str | None,
) -> None:
    """AC-F002-004 (validation variants): no partial write, no echoed values."""
    body = insurance()
    mutate(body)
    before = await cp02.row_counts(database)
    r = await api.post(URL, headers=source_a(), json=body)
    assert r.status_code == status, r.text
    if pointer:
        assert pointer in {e["pointer"] for e in r.json()["errors"]}
    assert "user@example.com" not in r.text
    assert "6580000001" not in r.text
    assert await cp02.row_counts(database) == before


async def test_transport_defects(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-004: 413 for > 64 KiB, 400 malformed JSON, 415 wrong content type."""
    before = await cp02.row_counts(database)
    big = insurance()
    big["variables"]["customer"]["name"] = "x" * (65 * 1024)
    r = await api.post(
        URL, headers={**source_a(), "content-type": "application/json"}, content=json.dumps(big)
    )
    assert (r.status_code, r.json()["code"]) == (413, "PAYLOAD_TOO_LARGE")
    r = await api.post(
        URL, headers={**source_a(), "content-type": "application/json"}, content=b'{"external'
    )
    assert (r.status_code, r.json()["code"]) == (400, "MALFORMED_REQUEST")
    r = await api.post(URL, headers={**source_a(), "content-type": "text/plain"}, content=b"hello")
    assert (r.status_code, r.json()["code"]) == (415, "UNSUPPORTED_MEDIA_TYPE")
    assert await cp02.row_counts(database) == before


@pytest.mark.parametrize(
    ("mutate", "pointer", "code"),
    [
        (lambda v: v["policy"].pop("product_type"), "/variables/policy/product_type", "required"),
        (
            lambda v: v["policy"].update(policy_term_years="20"),
            "/variables/policy/policy_term_years",
            "type",
        ),
        (
            lambda v: v["policy"].update(product_type="CAR"),
            "/variables/policy/product_type",
            "enum",
        ),
        (
            lambda v: v["policy"].update(policy_reference="lower"),
            "/variables/policy/policy_reference",
            "pattern",
        ),
        (lambda v: v.update(agent_ref="A1"), "/variables/agent_ref", "unknown_field"),
    ],
)
async def test_variable_defects(
    api: httpx.AsyncClient,
    database: Database,
    world: dict[str, Any],
    mutate: Any,
    pointer: str,
    code: str,
) -> None:
    """AC-F002-005."""
    body = insurance()
    mutate(body["variables"])
    before = await cp02.row_counts(database)
    r = await api.post(URL, headers=source_a(), json=body)
    assert r.status_code == 422, r.text
    assert {"pointer": pointer, "code": code} in r.json()["errors"]
    assert await cp02.row_counts(database) == before


async def test_unsupported_program(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-005: granted but no ACTIVE version for the program/market."""
    settings = api.app.state.settings  # type: ignore[attr-defined]
    async with database.unit_of_work() as s:
        org_id, _ = await cp02.org_writer(database, settings)
        await configuration.ensure_program(s, org_id, "EMPTY_PROGRAM", "SG", "No versions")
    async with database.unit_of_work() as s:
        await s.execute(
            text(
                "INSERT INTO source_program_grants "
                "(source_id, program_code, market_code, granted_by) "
                "VALUES (:s, 'EMPTY_PROGRAM', 'SG', 'test')"
            ),
            {"s": world["A"].id},
        )
    r = await api.post(
        URL, headers=source_a(), json=insurance() | {"program_code": "EMPTY_PROGRAM"}
    )
    assert r.status_code == 422
    assert r.json()["errors"] == [{"pointer": "/program_code", "code": "unsupported_program"}]


async def test_survey_code_rules(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-006."""
    before = await cp02.row_counts(database)
    r = await api.post(URL, headers=source_a(), json=insurance() | {"survey_code": "OTHER_SURVEY"})
    assert r.status_code == 422
    assert r.json()["errors"] == [{"pointer": "/survey_code", "code": "survey_not_permitted"}]
    assert await cp02.row_counts(database) == before
    r = await api.post(
        URL, headers=source_a(), json=insurance("SYN-REQ-SURVEY") | {"survey_code": "PSV_STANDARD"}
    )
    assert r.status_code == 201
    async with database.session() as s:
        a = await cases.current_assignment(s, uuid.UUID(r.json()["case_id"]))
    assert a is not None
    assert (a.survey_code, a.basis) == ("PSV_STANDARD", "REQUESTED_SURVEY")


async def test_identical_replay(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-007: reordered keys / whitespace -> original receipt, no business rows."""
    first = await api.post(URL, headers=source_a(), json=insurance())
    before = await cp02.row_counts(database)
    reordered = dict(reversed(list(insurance().items())))
    raw = json.dumps(reordered, indent=4)
    r = await api.post(URL, headers={**source_a(), "content-type": "application/json"}, content=raw)
    assert r.status_code == 200
    assert r.json() == first.json()
    after = await cp02.row_counts(database)
    assert after["audit_events"] == before["audit_events"] + 1
    assert {k: v for k, v in after.items() if k != "audit_events"} == {
        k: v for k, v in before.items() if k != "audit_events"
    }
    assert await _audit_count(database, "intake.request_replayed") == 1


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b["variables"]["policy"]["premium"].update(amount="900.00"),
        lambda b: b.update(phone_number="+6580000099"),
        lambda b: b.update(survey_code="PSV_STANDARD"),
    ],
)
async def test_conflicting_replay(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any], mutate: Any
) -> None:
    """AC-F002-008."""
    first = await api.post(URL, headers=source_a(), json=insurance())
    async with database.session() as s:
        snap = await cases.snapshot(s, uuid.UUID(first.json()["case_id"]))
        original = (snap.ciphertext, snap.nonce)
    before = await cp02.row_counts(database)
    body = insurance()
    mutate(body)
    r = await api.post(URL, headers=source_a(), json=body)
    assert (r.status_code, r.json()["code"]) == (409, "IDEMPOTENCY_CONFLICT")
    async with database.session() as s:
        snap = await cases.snapshot(s, uuid.UUID(first.json()["case_id"]))
    assert (snap.ciphertext, snap.nonce) == original
    after = await cp02.row_counts(database)
    assert after["audit_events"] == before["audit_events"] + 1
    assert await _audit_count(database, "intake.request_conflict") == 1


async def test_fingerprint_is_keyed_and_contains_no_context(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-010."""
    body = insurance()
    await api.post(URL, headers=source_a(), json=body)
    await api.post(URL, headers=source_b(), json=body)
    keyring = api.app.state.keyring  # type: ignore[attr-defined]
    fields = {k: body[k] for k in ("program_code", "market_code", "phone_number", "variables")}
    async with database.session() as s:
        rows = list((await s.execute(select(CallbackRequest))).scalars())
        raw = (
            (await s.execute(text("SELECT row_to_json(r)::text FROM callback_requests r")))
            .scalars()
            .all()
        )
    assert len(rows) == 2
    assert all(r.payload_hash == keyring.fingerprint(fields) for r in rows)
    assert rows[0].payload_hash != hashlib.sha256(rfc8785.dumps(fields)).hexdigest()
    assert all(r.hash_key_id == keyring.hmac_key_id for r in rows)
    for line in raw:
        for secret in ("Synthetic Test Customer", "+6580000001", "SYN-POL-0001"):
            assert secret not in line


async def test_single_transaction_write_set(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-011: 1/1/1/1 rows, matching events/outbox, schema-valid envelopes, one xmin."""
    before = await cp02.row_counts(database)
    r = await api.post(URL, headers=source_a(), json=insurance())
    after = await cp02.row_counts(database)
    delta = {k: after[k] - before[k] for k in after}
    assert delta == {
        "callback_requests": 1,
        "callback_cases": 1,
        "case_context_snapshots": 1,
        "case_assignments": 1,
        "case_events": 2,
        "outbox_events": 2,
        "audit_events": 1,
    }
    case_id = r.json()["case_id"]
    async with database.session() as s:
        events = (
            await s.execute(
                text(
                    "SELECT event_id, event_type FROM case_events "
                    "WHERE case_id = :c ORDER BY sequence"
                ),
                {"c": case_id},
            )
        ).all()
        outbox = (
            await s.execute(
                text("SELECT event_id, envelope FROM outbox_events WHERE aggregate_id = :c"),
                {"c": case_id},
            )
        ).all()
        xmins = (
            await s.execute(
                text(
                    "SELECT DISTINCT x FROM (SELECT xmin::text x FROM callback_requests "
                    "UNION ALL SELECT xmin::text FROM callback_cases "
                    "UNION ALL SELECT xmin::text FROM case_context_snapshots "
                    "UNION ALL SELECT xmin::text FROM case_assignments "
                    "UNION ALL SELECT xmin::text FROM case_events "
                    "UNION ALL SELECT xmin::text FROM outbox_events) t"
                )
            )
        ).all()
    assert [e[1] for e in events] == ["CALLBACK_REQUEST_ACCEPTED", "CASE_ASSIGNED"]
    assert {e[0] for e in events} == {o[0] for o in outbox}
    for _, envelope in outbox:
        Draft202012Validator(ENVELOPE).validate(envelope)
        Draft202012Validator(CP02_EVENTS).validate(envelope)
    assert len(xmins) == 1


async def test_pending_assignment(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-012: no default survey, and a requested survey without an ACTIVE version."""
    r = await api.post(URL, headers=source_a(), json=follow_up())
    assert (r.status_code, r.json()["status"]) == (201, "PENDING_ASSIGNMENT")
    r2 = await api.post(
        URL, headers=source_a(), json=follow_up("SFU-REQ-2") | {"survey_code": "SFU_STANDARD"}
    )
    assert r2.json()["status"] == "PENDING_ASSIGNMENT"
    async with database.session() as s:
        c1 = await s.get(CallbackCase, uuid.UUID(r.json()["case_id"]))
        c2 = await s.get(CallbackCase, uuid.UUID(r2.json()["case_id"]))
        assert c1 is not None
        assert c2 is not None
        assert c1.assignment_reason == "NO_DEFAULT_SURVEY"
        assert c2.assignment_reason == "NO_ACTIVE_SURVEY_VERSION"
        assert await cases.current_assignment(s, c1.id) is None
        types = (
            (
                await s.execute(
                    text("SELECT event_type FROM case_events WHERE case_id = :c ORDER BY sequence"),
                    {"c": c1.id},
                )
            )
            .scalars()
            .all()
        )
    assert types == ["CALLBACK_REQUEST_ACCEPTED", "CASE_ASSIGNMENT_REQUIRED"]


async def test_receipt_only_and_no_call_activity(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-014."""
    await api.post(URL, headers=source_a(), json=insurance())
    async with database.session() as s:
        attempts = await s.scalar(text("SELECT count(*) FROM call_attempts"))
        types = set(
            (await s.execute(text("SELECT DISTINCT event_type FROM outbox_events"))).scalars()
        )
    assert attempts == 0
    assert types <= {
        "CALLBACK_REQUEST_ACCEPTED",
        "CASE_ASSIGNED",
        "CASE_ASSIGNMENT_REQUIRED",
        "CASE_STATUS_CHANGED",
        "CASE_CANCEL_REQUESTED",
    }


async def test_source_reads_only_own_cases(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-015."""
    own = (await api.post(URL, headers=source_a(), json=insurance())).json()["case_id"]
    other = (await api.post(URL, headers=source_b(), json=insurance())).json()["case_id"]
    r = await api.get(f"/api/v1/callback-cases/{own}", headers=source_a())
    assert r.status_code == 200
    assert set(r.json()) == {
        "case_id",
        "external_reference_id",
        "program_code",
        "market_code",
        "status",
        "created_at",
        "updated_at",
    }
    b = await api.get(f"/api/v1/callback-cases/{other}", headers=source_a())
    rnd = await api.get(f"/api/v1/callback-cases/{uuid.uuid4()}", headers=source_a())
    assert b.status_code == rnd.status_code == 404

    def strip(j: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in j.items() if k != "correlation_id"}

    assert strip(b.json()) == strip(rnd.json())
    assert (
        await api.get(f"/api/v1/callback-cases/{own}/result", headers=source_a())
    ).status_code == 404
    no_read = await api.get(
        f"/api/v1/callback-cases/{own}",
        headers=cp02.auth(tokens.machine_token(cp02.CLIENT_A, "callbacks.write")),
    )
    assert no_read.status_code == 403


async def test_manual_intake_scope(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-016: same pipeline; source, program and market scope enforced server-side."""
    url = "/api/v1/manual-callback-requests"
    body = follow_up("MAN-REQ-000001") | {"source_code": "SYNTH_MANUAL"}
    r = await api.post(url, headers=staff("ops"), json=body)
    assert r.status_code == 201, r.text
    async with database.session() as s:
        actor = (
            await s.execute(
                text("SELECT actor_type FROM audit_events WHERE action = 'intake.request_accepted'")
            )
        ).scalar_one()
    assert actor == "STAFF"
    before = await cp02.row_counts(database)
    assert (
        await api.post(
            url,
            headers=staff("ops"),
            json=body | {"source_code": "SYNTH_SOURCE_A", "external_reference_id": "M2"},
        )
    ).status_code == 404
    assert (
        await api.post(
            url,
            headers=staff("ops"),
            json=body | {"source_code": "NOPE", "external_reference_id": "M3"},
        )
    ).status_code == 404
    my = await api.post(
        url, headers=staff("ops"), json=body | {"market_code": "MY", "external_reference_id": "M4"}
    )
    assert (my.status_code, my.json()["code"]) == (403, "PROGRAM_NOT_PERMITTED")
    denied = await api.post(
        url, headers=staff("reviewer"), json=body | {"external_reference_id": "M5"}
    )
    assert (denied.status_code, denied.json()["code"]) == (403, "PERMISSION_DENIED")
    after = await cp02.row_counts(database)
    assert {k: v for k, v in after.items() if k != "audit_events"} == {
        k: v for k, v in before.items() if k != "audit_events"
    }


async def test_manual_intake_disallowed_program(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-016: program version without manual_intake_allowed -> 403."""
    async with database.unit_of_work() as s:
        # factory-only flag flip on a DRAFT-equivalent fixture: create a new program for the test
        org_id, _ = await cp02.org_writer(database, api.app.state.settings)  # type: ignore[attr-defined]
        pid = await configuration.ensure_program(s, org_id, "NO_MANUAL", "SG", "No manual")
        pv = await configuration.load_program_version(
            s,
            program_id=pid,
            version_no=1,
            state="ACTIVE",
            input_schema=cp02.schema("SERVICE_FOLLOW_UP.v1"),
            test_only=True,
            manual_intake_allowed=False,
            specs_path=str(SPECS),
            now=datetime.now(UTC),
        )
        assert pv
        await s.execute(
            text(
                "INSERT INTO source_program_grants "
                "(source_id, program_code, market_code, granted_by) "
                "SELECT id, 'NO_MANUAL', 'SG', 't' FROM source_systems "
                "WHERE source_code = 'SYNTH_MANUAL'"
            )
        )
    body = follow_up("MAN-NM-1") | {"source_code": "SYNTH_MANUAL", "program_code": "NO_MANUAL"}
    r = await api.post("/api/v1/manual-callback-requests", headers=staff("ops"), json=body)
    assert (r.status_code, r.json()["code"]) == (403, "PROGRAM_NOT_PERMITTED")


async def test_different_programs_same_tables(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-020: insurance and service follow-up share the endpoint and tables."""
    a = await api.post(URL, headers=source_a(), json=insurance())
    b = await api.post(URL, headers=source_a(), json=follow_up())
    assert a.status_code == b.status_code == 201
    keyring = api.app.state.keyring  # type: ignore[attr-defined]
    async with database.session() as s:
        for resp, body in ((a, insurance()), (b, follow_up())):
            snap = await cases.snapshot(s, uuid.UUID(resp.json()["case_id"]))
            doc = cases.decrypt_context(keyring, snap)
            assert doc == {"variables": body["variables"], "phone_number": body["phone_number"]}
        pins = (
            await s.execute(
                text(
                    "SELECT DISTINCT program_version_id, input_schema_hash "
                    "FROM case_context_snapshots"
                )
            )
        ).all()
    assert len(pins) == 2


async def test_schema_evolution_compatibility_and_replay(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-022 / AC-F002-023: v1 case unchanged after v2 activation; identical replay 200;
    new v1-shaped request 422; v2-shaped request pinned to v2."""
    first = await api.post(URL, headers=source_a(), json=insurance())
    case_id = uuid.UUID(first.json()["case_id"])
    async with database.session() as s:
        before_case = (
            await s.execute(
                text("SELECT row_to_json(c)::text FROM callback_cases c WHERE id = :i"),
                {"i": case_id},
            )
        ).scalar_one()
        before_snap = (
            await s.execute(
                text(
                    "SELECT row_to_json(c)::text FROM case_context_snapshots c WHERE case_id = :i"
                ),
                {"i": case_id},
            )
        ).scalar_one()
        v1 = (
            await s.execute(
                select(ProgramVersion)
                .join(Program)
                .where(
                    Program.program_code == "POST_SALE_VERIFICATION", ProgramVersion.version_no == 1
                )
            )
        ).scalar_one()
        v2 = (
            await s.execute(
                select(ProgramVersion)
                .join(Program)
                .where(
                    Program.program_code == "POST_SALE_VERIFICATION", ProgramVersion.version_no == 2
                )
            )
        ).scalar_one()
        v1_content = (v1.input_schema_hash, v1.content_hash)
    async with database.unit_of_work() as s:
        await configuration.activate_program_version(s, v2.id, datetime.now(UTC))
    before = await cp02.row_counts(database)
    replay = await api.post(URL, headers=source_a(), json=insurance())
    assert replay.status_code == 200
    assert replay.json() == first.json()
    after = await cp02.row_counts(database)
    assert {k: v for k, v in after.items() if k != "audit_events"} == {
        k: v for k, v in before.items() if k != "audit_events"
    }
    shaped_v1 = await api.post(URL, headers=source_a(), json=insurance("SYN-REQ-000002"))
    assert shaped_v1.status_code == 422
    assert {"pointer": "/variables/policy/riders", "code": "required"} in shaped_v1.json()["errors"]
    v2_body = cp02.example("05-after-evolution-v2.request.json")
    new = await api.post(URL, headers=source_a(), json=v2_body)
    assert new.status_code == 201
    async with database.session() as s:
        pinned = await s.get(CallbackCase, uuid.UUID(new.json()["case_id"]))
        assert pinned is not None
        assert pinned.program_version_id == v2.id
        assert (
            await s.execute(
                text("SELECT row_to_json(c)::text FROM callback_cases c WHERE id = :i"),
                {"i": case_id},
            )
        ).scalar_one() == before_case
        assert (
            await s.execute(
                text(
                    "SELECT row_to_json(c)::text FROM case_context_snapshots c WHERE case_id = :i"
                ),
                {"i": case_id},
            )
        ).scalar_one() == before_snap
        v1_after = await s.get(ProgramVersion, v1.id)
        assert v1_after is not None
        assert (v1_after.input_schema_hash, v1_after.content_hash) == v1_content
        assert v1_after.state == "SUPERSEDED"
        snap = await cases.snapshot(s, case_id)
        doc = cases.decrypt_context(api.app.state.keyring, snap)  # type: ignore[attr-defined]
        pinned_v1 = await configuration.get_program_version(s, snap.program_version_id)
    assert pinned_v1 is not None
    assert pinned_v1.input_schema_hash == snap.input_schema_hash
    assert not list(Draft202012Validator(pinned_v1.input_schema).iter_errors(doc["variables"]))
    detail = await api.get(f"/api/v1/callback-cases/{case_id}", headers=staff("supervisor"))
    labels = {f["pointer"] for f in detail.json()["context_summary"]["fields"]}
    assert "/policy/riders" not in labels


@pytest.mark.parametrize(
    ("program", "mutate", "pointer", "code"),
    [
        (
            "v2",
            lambda v: v["policy"]["premium"].update(amount=800),
            "/variables/policy/premium/amount",
            "type",
        ),
        (
            "v2",
            lambda v: v["policy"]["premium"].pop("currency"),
            "/variables/policy/premium/currency",
            "required",
        ),
        (
            "v2",
            lambda v: v["policy"]["riders"][0].update(rider_code="bad code"),
            "/variables/policy/riders/0/rider_code",
            "pattern",
        ),
        (
            "v2",
            lambda v: v["policy"]["riders"][0].update(extra=1),
            "/variables/policy/riders/0/extra",
            "unknown_field",
        ),
        (
            "v2",
            lambda v: v["policy"].update(riders=[{"rider_code": "R1"}] * 11),
            "/variables/policy/riders",
            "max_items",
        ),
        (
            "v2",
            lambda v: v["policy"].update(purchase_date="2026-02-30"),
            "/variables/policy/purchase_date",
            "format",
        ),
        (
            "sfu",
            lambda v: v["follow_up"].update(topics=["SATISFACTION", "SATISFACTION"]),
            "/variables/follow_up/topics",
            "unique_items",
        ),
        (
            "sfu",
            lambda v: v["service_request"].update(closed_at="yesterday"),
            "/variables/service_request/closed_at",
            "format",
        ),
        (
            "sfu",
            lambda v: v["follow_up"].update(previous_score=11),
            "/variables/follow_up/previous_score",
            "maximum",
        ),
    ],
)
async def test_nested_validation_pointers(
    api: httpx.AsyncClient,
    database: Database,
    world: dict[str, Any],
    program: str,
    mutate: Any,
    pointer: str,
    code: str,
) -> None:
    """AC-F002-025."""
    if program == "v2":
        async with database.session() as s:
            v2 = (
                await s.execute(
                    select(ProgramVersion)
                    .join(Program)
                    .where(
                        Program.program_code == "POST_SALE_VERIFICATION",
                        ProgramVersion.version_no == 2,
                    )
                )
            ).scalar_one()
        async with database.unit_of_work() as s:
            await configuration.activate_program_version(s, v2.id, datetime.now(UTC))
        body = copy.deepcopy(cp02.example("05-after-evolution-v2.request.json"))
    else:
        body = follow_up()
    mutate(body["variables"])
    before = await cp02.row_counts(database)
    r = await api.post(URL, headers=source_a(), json=body)
    assert r.status_code == 422, r.text
    assert {"pointer": pointer, "code": code} in r.json()["errors"]
    assert await cp02.row_counts(database) == before


async def test_replay_never_bypasses_current_authorisation(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F002-028."""
    first = await api.post(URL, headers=source_a(), json=insurance())
    case_id = first.json()["case_id"]
    a = world["A"]
    async with database.unit_of_work() as s:
        await s.execute(text("UPDATE source_systems SET active = false WHERE id = :i"), {"i": a.id})
    r = await api.post(URL, headers=source_a(), json=insurance())
    assert (r.status_code, r.json()["code"]) == (403, "SOURCE_INACTIVE")
    assert case_id not in r.text
    async with database.unit_of_work() as s:
        await s.execute(text("UPDATE source_systems SET active = true WHERE id = :i"), {"i": a.id})
        await s.execute(
            text(
                "DELETE FROM source_program_grants "
                "WHERE source_id = :i AND program_code = 'POST_SALE_VERIFICATION'"
            ),
            {"i": a.id},
        )
    r = await api.post(URL, headers=source_a(), json=insurance())
    assert (r.status_code, r.json()["code"]) == (403, "PROGRAM_NOT_PERMITTED")
    assert case_id not in r.text
    r = await api.post(URL, headers=source_a("callbacks.read"), json=insurance())
    assert (r.status_code, r.json()["code"]) == (403, "PERMISSION_DENIED")
    b = await api.post(URL, headers=source_b(), json=insurance())
    assert b.status_code == 201
    assert b.json()["case_id"] != case_id

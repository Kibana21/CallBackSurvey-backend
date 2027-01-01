"""Covers AC-F003-001..009, -011, -012, -015 / TC-F003-001..009, -011, -012, -015."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from callbacksurvey.core.db import Database
from callbacksurvey.modules.audit.writer import AuditWriter
from callbacksurvey.modules.cases import service as cases
from tests.support import cp02
from tests.support.cp02 import SENTINEL, follow_up, insurance, source_a, source_b, staff

pytestmark = pytest.mark.db
INTAKE = "/api/v1/callback-requests"
CASES = "/api/v1/callback-cases"


@pytest.fixture
async def world(api: httpx.AsyncClient, database: Database) -> dict[str, Any]:
    return await cp02.cp02_world(api, database)


async def _new(api: httpx.AsyncClient, ref: str, *, src: str = "A", generic: bool = False) -> str:
    body = follow_up(ref) if generic else insurance(ref)
    r = await api.post(INTAKE, headers=source_a() if src == "A" else source_b(), json=body)
    assert r.status_code == 201, r.text
    return str(r.json()["case_id"])


async def _grant(api: httpx.AsyncClient, sub: str, role: str, **scope: Any) -> None:
    r = await api.post(
        "/api/v1/access/role-assignments",
        headers=staff("platform-admin"),
        json={
            "principal_type": "USER",
            "principal_ref": f"synthetic:{sub}",
            "role_code": role,
            "scope": {
                "organisation_code": "SYNTH_ORG",
                "market_codes": scope.get("markets"),
                "program_codes": scope.get("programs"),
                "source_codes": scope.get("sources"),
            },
            "reason": "test scope",
            "expires_at": None,
        },
    )
    assert r.status_code == 201, r.text


async def _counts(database: Database) -> dict[str, int]:
    return await cp02.row_counts(database)


async def test_list_scope_isolation(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F003-001."""
    a1 = await _new(api, "A-1")
    b1 = await _new(api, "B-1", src="B")
    await _grant(api, "ops-a", "OPERATIONS_OFFICER", markets=["SG"], sources=["SYNTH_SOURCE_A"])
    await _grant(api, "ops-my", "OPERATIONS_OFFICER", markets=["MY"])

    def ids(r: httpx.Response) -> set[str]:
        return {c["case_id"] for c in r.json()["items"]}

    assert ids(await api.get(CASES, headers=staff("ops"))) == {a1, b1}
    assert ids(await api.get(CASES, headers=staff("ops-a"))) == {a1}
    assert ids(await api.get(CASES, headers=staff("ops-my"))) == set()
    assert ids(await api.get(CASES, headers=staff("supervisor"))) == {a1, b1}
    admin = await api.get(CASES, headers=staff("platform-admin"))
    assert (admin.status_code, admin.json()["code"]) == (403, "PERMISSION_DENIED")
    machine = await api.get(CASES, headers=source_a())
    assert (machine.status_code, machine.json()["code"]) == (403, "CREDENTIAL_TYPE_NOT_PERMITTED")
    assert (await api.get(f"{CASES}/{b1}", headers=staff("ops-a"))).status_code == 404
    assert (await api.get(f"{CASES}/{b1}", headers=staff("ops-my"))).status_code == 404


async def test_full_pages_when_scope_filters(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F003-001: scope is applied in SQL, so pages stay full."""
    for i in range(6):
        await _new(api, f"MIX-A-{i}")
        await _new(api, f"MIX-B-{i}", src="B")
    await _grant(api, "ops-a", "OPERATIONS_OFFICER", markets=["SG"], sources=["SYNTH_SOURCE_A"])
    r = await api.get(CASES, headers=staff("ops-a"), params={"limit": 5})
    assert len(r.json()["items"]) == 5
    assert all(c["source_code"] == "SYNTH_SOURCE_A" for c in r.json()["items"])


async def test_filters_and_stable_cursor(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any], clock: Any
) -> None:
    """AC-F003-002."""
    for i in range(30):
        clock.advance(1)
        await _new(api, f"PAGE-{i:02d}", generic=i % 3 == 0)
    headers = staff("supervisor")
    seen: list[str] = []
    r = await api.get(CASES, headers=headers, params={"limit": 25})
    seen += [c["case_id"] for c in r.json()["items"]]
    cursor = r.json()["next_cursor"]
    for i in range(3):  # inserted while paging: newer, so never in later pages
        clock.advance(1)
        await _new(api, f"LATE-{i}")
    r2 = await api.get(CASES, headers=headers, params={"limit": 25, "cursor": cursor})
    seen += [c["case_id"] for c in r2.json()["items"]]
    assert r2.json()["next_cursor"] is None
    assert len(seen) == len(set(seen)) == 30
    created = [c["created_at"] for c in r.json()["items"] + r2.json()["items"]]
    assert created == sorted(created, reverse=True)
    for params, expected in (
        ({"program_code": "SERVICE_FOLLOW_UP"}, 10),
        ({"status": "PENDING_ASSIGNMENT"}, 10),
        ({"status": "READY"}, 23),
        ({"external_reference_id": "PAGE-05"}, 1),
        ({"source_code": "SYNTH_SOURCE_A", "market_code": "SG"}, 33),
    ):
        got = await api.get(CASES, headers=headers, params={**params, "limit": 100})
        assert len(got.json()["items"]) == expected, params
    tampered = await api.get(CASES, headers=headers, params={"cursor": "not-a-cursor"})
    assert tampered.status_code == 422
    reused = await api.get(CASES, headers=headers, params={"cursor": cursor, "status": "READY"})
    assert reused.status_code == 422
    assert reused.json()["errors"] == [{"pointer": "/query/cursor", "code": "invalid_cursor"}]


async def test_masked_projections(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F003-003: INTERNAL only in clear; sentinel never in list/detail/timeline."""
    body = insurance("MASK-1")
    body["variables"]["customer"]["name"] = SENTINEL
    body["variables"]["policy"]["policy_reference"] = "SENT-7F3C"
    r = await api.post(INTAKE, headers=source_a(), json=body)
    ins_id = r.json()["case_id"]
    sfu_id = await _new(api, "MASK-2", generic=True)
    headers = staff("supervisor")
    listing = await api.get(CASES, headers=headers)
    ins = (await api.get(f"{CASES}/{ins_id}", headers=headers)).json()
    sfu = (await api.get(f"{CASES}/{sfu_id}", headers=headers)).json()
    timeline = await api.get(f"{CASES}/{ins_id}/timeline", headers=headers)
    for text_ in (listing.text, str(ins), timeline.text):
        assert SENTINEL not in text_
        assert "SENT-7F3C" not in text_
    assert all(f["masked"] for f in ins["context_summary"]["fields"])
    clear = [f for f in sfu["context_summary"]["fields"] if not f["masked"]]
    assert clear == [
        {
            "pointer": "/campaign_code",
            "label": "Campaign code",
            "classification": "INTERNAL",
            "masked": False,
            "value": "SYN_DEC_FOLLOWUP",
        }
    ]
    assert "context_summary" not in listing.json()["items"][0]


async def test_context_retrieval(
    api: httpx.AsyncClient,
    database: Database,
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-F003-004: in scope, audited before disclosure, no-store; audit failure -> 503."""
    cid = await _new(api, "CTX-1")
    r = await api.get(f"{CASES}/{cid}/context", headers=staff("supervisor"))
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.json()["variables"] == insurance()["variables"]
    assert r.json()["phone_number"] == insurance()["phone_number"]
    async with database.session() as s:
        details = (
            await s.execute(
                text("SELECT details::text FROM audit_events WHERE action = 'case.context_viewed'")
            )
        ).scalar_one()
    assert "/customer/name" in details
    assert "Synthetic Test Customer" not in details
    assert (await api.get(f"{CASES}/{cid}/context", headers=staff("ops"))).status_code == 403
    assert (await api.get(f"{CASES}/{cid}/context", headers=staff("auditor"))).status_code == 403
    assert (await api.get(f"{CASES}/{cid}/context", headers=staff("reviewer"))).status_code == 404
    await _grant(api, "sup-my", "SUPERVISOR", markets=["MY"])
    assert (await api.get(f"{CASES}/{cid}/context", headers=staff("sup-my"))).status_code == 404
    opened: list[str] = []
    original_decrypt = cases.decrypt_context

    def spy(*a: Any, **k: Any) -> Any:
        opened.append("x")
        return original_decrypt(*a, **k)

    async def failing(self: AuditWriter, session: Any, entry: Any) -> Any:
        raise RuntimeError("audit down")

    monkeypatch.setattr(cases, "decrypt_context", spy)
    monkeypatch.setattr(AuditWriter, "append", failing)
    down = await api.get(f"{CASES}/{cid}/context", headers=staff("supervisor"))
    assert (down.status_code, down.json()["code"]) == (503, "DEPENDENCY_UNAVAILABLE")
    assert "Synthetic Test Customer" not in down.text
    assert opened == []


async def test_dimensions_stay_separate(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F003-005: terminal synthetic attempts never change case status or outcome."""
    cid = await _new(api, "DIM-1")
    await cp02.add_ended_attempt(database, uuid.UUID(cid), "ENDED", "NO_ANSWER")
    await cp02.add_ended_attempt(database, uuid.UUID(cid), "FAILED", "CONNECTION_FAILED")
    d = (await api.get(f"{CASES}/{cid}", headers=staff("supervisor"))).json()
    assert (d["status"], d["effective_outcome"], d["has_live_attempt"]) == ("READY", None, False)


async def test_timeline(api: httpx.AsyncClient, database: Database, world: dict[str, Any]) -> None:
    """AC-F003-006."""
    cid = await _new(api, "TL-1")
    await api.post(
        f"{CASES}/{cid}/cancel",
        headers=staff("ops"),
        json={"reason_code": "DUPLICATE_REQUEST", "expected_row_version": 0},
    )
    items: list[dict[str, Any]] = []
    cursor = None
    while True:
        params = {"limit": 1} | ({"cursor": cursor} if cursor else {})
        r = await api.get(f"{CASES}/{cid}/timeline", headers=staff("supervisor"), params=params)
        items += r.json()["items"]
        cursor = r.json()["next_cursor"]
        if cursor is None:
            break
    assert [i["event_type"] for i in items] == [
        "CALLBACK_REQUEST_ACCEPTED",
        "CASE_ASSIGNED",
        "CASE_STATUS_CHANGED",
    ]
    assert [i["sequence"] for i in items] == [1, 2, 3]
    assert items[0]["to_status"] == "READY"
    assert (items[2]["from_status"], items[2]["to_status"], items[2]["code"]) == (
        "READY",
        "CANCELLED",
        "DUPLICATE_REQUEST",
    )
    assert items[1]["code"] == "DEFAULT_SURVEY"
    src = await api.get(f"{CASES}/{cid}/timeline", headers=source_a())
    assert (src.status_code, src.json()["code"]) == (403, "CREDENTIAL_TYPE_NOT_PERMITTED")


async def test_cancel_ready_and_pending(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F003-007."""
    for cid in (await _new(api, "CX-1"), await _new(api, "CX-2", generic=True)):
        before = await _counts(database)
        r = await api.post(
            f"{CASES}/{cid}/cancel",
            headers=staff("ops"),
            json={"reason_code": "SOURCE_WITHDRAWN", "expected_row_version": 0},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["status"], body["row_version"]) == ("CANCELLED", 1)
        assert body["cancellation"]["state"] == "COMPLETED"
        assert body["cancellation"]["reason_code"] == "SOURCE_WITHDRAWN"
        after = await _counts(database)
        assert (
            after["case_events"] - before["case_events"],
            after["outbox_events"] - before["outbox_events"],
            after["audit_events"] - before["audit_events"],
        ) == (1, 1, 1)
        async with database.session() as s:
            q = text(
                "SELECT DISTINCT x FROM ("
                " SELECT xmin::text x FROM callback_cases WHERE id = :c"
                " UNION ALL SELECT xmin::text FROM case_events"
                "   WHERE case_id = :c AND event_type = 'CASE_STATUS_CHANGED'"
                " UNION ALL SELECT xmin::text FROM outbox_events"
                "   WHERE aggregate_id = :c AND event_type = 'CASE_STATUS_CHANGED'"
                ") t"
            )
            xmins = (await s.execute(q, {"c": cid})).all()
        assert len(xmins) == 1
    free_text = await api.post(
        f"{CASES}/{await _new(api, 'CX-3')}/cancel",
        headers=staff("ops"),
        json={"reason_code": "because I said so", "expected_row_version": 0},
    )
    assert free_text.status_code == 422


async def test_cancel_during_live_attempt(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F003-008 and AC-F003-012 (repeat)."""
    cid = await _new(api, "LIVE-1")
    await cp02.force_state(database, uuid.UUID(cid), "IN_PROGRESS", live_attempt=True)
    r = await api.post(
        f"{CASES}/{cid}/cancel",
        headers=staff("supervisor"),
        json={"reason_code": "CUSTOMER_REQUEST", "expected_row_version": 0},
    )
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "IN_PROGRESS"
    assert body["cancel_requested_at"] is not None
    assert body["cancellation"]["state"] == "REQUESTED"
    assert body["has_live_attempt"] is True
    before = await _counts(database)
    for version in (0, 1):
        again = await api.post(
            f"{CASES}/{cid}/cancel",
            headers=staff("supervisor"),
            json={"reason_code": "CUSTOMER_REQUEST", "expected_row_version": version},
        )
        assert (again.status_code, again.json()["code"]) == (409, "CANCEL_ALREADY_REQUESTED")
    assert await _counts(database) == before


async def test_cancel_rejections_and_race(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F003-009 and AC-F003-012."""
    for status in (
        "CLOSED",
        "SCHEDULED",
        "PENDING_EVALUATION",
        "PENDING_REVIEW",
        "IN_REVIEW",
        "IN_PROGRESS",
    ):
        cid = await _new(api, f"REJ-{status}")
        await cp02.force_state(database, uuid.UUID(cid), status)
        before = await _counts(database)
        r = await api.post(
            f"{CASES}/{cid}/cancel",
            headers=staff("supervisor"),
            json={"reason_code": "OTHER", "expected_row_version": 0},
        )
        assert (r.status_code, r.json()["code"]) == (409, "INVALID_STATE_TRANSITION"), status
        assert await _counts(database) == before
    cid = await _new(api, "REJ-STALE")
    stale = await api.post(
        f"{CASES}/{cid}/cancel",
        headers=staff("ops"),
        json={"reason_code": "OTHER", "expected_row_version": 7},
    )
    assert (stale.status_code, stale.json()["code"]) == (409, "VERSION_CONFLICT")
    done = await api.post(
        f"{CASES}/{cid}/cancel",
        headers=staff("ops"),
        json={"reason_code": "OTHER", "expected_row_version": 0},
    )
    assert done.status_code == 200
    before = await _counts(database)
    for version in (0, 1):
        again = await api.post(
            f"{CASES}/{cid}/cancel",
            headers=staff("ops"),
            json={"reason_code": "OTHER", "expected_row_version": version},
        )
        assert (again.status_code, again.json()["code"]) == (409, "ALREADY_CANCELLED")
    assert await _counts(database) == before
    assert (
        await api.post(
            f"{CASES}/{cid}/cancel",
            headers=staff("reviewer"),
            json={"reason_code": "OTHER", "expected_row_version": 1},
        )
    ).status_code == 403


async def test_unresolved_assignment_visible(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F003-011 (API part): assignment null with a controlled reason."""
    cid = await _new(api, "UNRES-1", generic=True)
    d = (await api.get(f"{CASES}/{cid}", headers=staff("ops"))).json()
    assert (d["assignment"], d["assignment_reason"]) == (None, "NO_DEFAULT_SURVEY")
    listing = (await api.get(CASES, headers=staff("ops"))).json()["items"]
    assert next(c for c in listing if c["case_id"] == cid)["assignment_state"] == "UNRESOLVED"


async def test_manual_intake_program_listing(
    api: httpx.AsyncClient, database: Database, world: dict[str, Any]
) -> None:
    """AC-F003-015."""
    r = await api.get("/api/v1/manual-intake/programs", headers=staff("ops"))
    assert r.status_code == 200
    items = r.json()["items"]
    assert {(i["program_code"], tuple(i["eligible_source_codes"])) for i in items} == {
        ("POST_SALE_VERIFICATION", ("SYNTH_MANUAL",)),
        ("SERVICE_FOLLOW_UP", ("SYNTH_MANUAL",)),
    }
    assert all(i["input_schema"]["type"] == "object" for i in items)
    await _grant(api, "ops-my", "OPERATIONS_OFFICER", markets=["MY"])
    assert (await api.get("/api/v1/manual-intake/programs", headers=staff("ops-my"))).json()[
        "items"
    ] == []
    assert (
        await api.get("/api/v1/manual-intake/programs", headers=staff("supervisor"))
    ).status_code == 403

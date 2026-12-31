"""Covers AC-F001-014 (correlation) and AC-F001-018 (problem errors) / TC-F001-014, TC-F001-018."""

from __future__ import annotations

import io
import json
import re

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from pydantic import BaseModel

from callbacksurvey.core.logging import configure_logging
from callbacksurvey.main import create_app
from tests.support.settings import make_settings

FORBIDDEN_IN_BODY = re.compile(r"Traceback|File \"|SELECT |INSERT |/Users/|\.py\b")


class Body(BaseModel):
    reason: str


def _client() -> tuple[TestClient, io.StringIO]:
    app = create_app(make_settings())
    router = APIRouter()

    @router.post("/api/v1/_test/echo")
    async def echo(body: Body) -> dict[str, str]:
        return {"reason": body.reason}

    @router.get("/api/v1/_test/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail /Users/x/file.py SELECT 1")

    app.include_router(router)
    stream = io.StringIO()
    configure_logging("INFO", stream=stream)
    return TestClient(app, raise_server_exceptions=False), stream


@pytest.mark.parametrize(
    ("sent", "expect_same"),
    [("abc-123_X.y", True), ("x" * 129, False), ("bad id!", False), (None, False)],
)
def test_correlation_header_echo_and_generation(sent: str | None, expect_same: bool) -> None:
    client, stream = _client()
    headers = {"X-Correlation-ID": sent} if sent is not None else {}
    r = client.get("/api/v1/unknown", headers=headers)
    cid = r.headers["x-correlation-id"]
    assert (cid == sent) is expect_same
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,128}", cid)
    assert r.json()["correlation_id"] == cid
    logged = [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]
    assert any(e.get("correlation_id") == cid and e["event"] == "http_request" for e in logged)


def test_problem_matrix() -> None:
    client, _ = _client()
    cases = [
        (
            client.post(
                "/api/v1/_test/echo", content=b"{bad", headers={"content-type": "application/json"}
            ),
            400,
            "MALFORMED_REQUEST",
        ),
        (
            client.post(
                "/api/v1/_test/echo", content=b"reason=x", headers={"content-type": "text/plain"}
            ),
            415,
            "UNSUPPORTED_MEDIA_TYPE",
        ),
        (client.post("/api/v1/_test/echo", json={"reason": 5}), 422, "VALIDATION_FAILED"),
        (client.get("/api/v1/does-not-exist"), 404, "NOT_FOUND"),
        (client.delete("/api/v1/_test/echo"), 405, "METHOD_NOT_ALLOWED"),
        (client.get("/api/v1/_test/boom"), 500, "INTERNAL_ERROR"),
    ]
    for resp, status, code in cases:
        assert resp.status_code == status, (code, resp.text)
        assert resp.headers["content-type"].startswith("application/problem+json")
        body = resp.json()
        assert body["code"] == code
        assert {"type", "title", "status", "code", "correlation_id"} <= body.keys()
        assert not FORBIDDEN_IN_BODY.search(resp.text), resp.text


def test_validation_errors_use_pointers_without_values() -> None:
    client, _ = _client()
    r = client.post("/api/v1/_test/echo", json={"reason": {"SENTINEL-7f3c": 1}})
    assert r.status_code == 422
    assert r.json()["errors"][0]["pointer"] == "/reason"
    assert "SENTINEL-7f3c" not in r.text


def test_method_not_allowed_carries_allow_header() -> None:
    client, _ = _client()
    r = client.delete("/api/v1/_test/echo")
    assert r.status_code == 405
    assert "POST" in r.headers["allow"]
    assert r.json()["code"] == "METHOD_NOT_ALLOWED"

"""Synthetic issuer: refuses outside local/test; enforces PKCE S256 (supports AC-F001-011/021)."""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

import httpx
import pytest
from tools.synthetic_issuer.app import IssuerSettings, RefusedEnvironmentError, create_issuer_app

SECRET = "local-test-client-secret-0001"  # pragma: allowlist secret


def _settings(tmp: Path, env: str = "test") -> IssuerSettings:
    return IssuerSettings(
        _env_file=None,
        app_env=env,
        synthetic_issuer_bff_client_secret=SECRET,
        synthetic_issuer_key_dir=str(tmp),
        synthetic_issuer_machine_clients={"m1": "machine-secret-value-01"},
    )


@pytest.mark.parametrize("env", ["staging", "production"])
def test_refuses_non_local_environments(env: str, tmp_path: Path) -> None:
    with pytest.raises(RefusedEnvironmentError):
        create_issuer_app(_settings(tmp_path, env))


async def test_code_flow_requires_pkce_and_issues_tokens(tmp_path: Path) -> None:
    app = create_issuer_app(_settings(tmp_path))
    verifier = "v" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://issuer"
    ) as c:
        base = {
            "client_id": "callbacksurvey-bff",
            "response_type": "code",
            "state": "s1",
            "redirect_uri": "http://localhost:3000/auth/callback",
            "nonce": "n1",
        }
        assert (
            await c.get(
                "/authorize",
                params={**base, "code_challenge": "x", "code_challenge_method": "plain"},
            )
        ).status_code == 400
        page = await c.get(
            "/authorize",
            params={**base, "code_challenge": challenge.decode(), "code_challenge_method": "S256"},
        )
        rid = re.search(r"name='rid' value='([^']+)'", page.text)
        assert rid
        sel = await c.post("/authorize/select", data={"rid": rid.group(1), "persona": "auditor"})
        code = re.search(r"code=([^&]+)", sel.headers["location"])
        assert code
        bad = await c.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code.group(1),
                "redirect_uri": base["redirect_uri"],
                "code_verifier": "wrong",
                "client_id": base["client_id"],
                "client_secret": SECRET,
            },
        )
        assert bad.status_code == 400  # wrong verifier; code consumed
        machine = await c.post(
            "/token",
            data={
                "grant_type": "client_credentials",
                "client_id": "m1",
                "client_secret": "machine-secret-value-01",  # pragma: allowlist secret
            },
        )
        assert machine.status_code == 200
        assert "access_token" in machine.json()


def test_settings_parse_environment_strings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("SYNTHETIC_ISSUER_BFF_CLIENT_SECRET", SECRET)
    monkeypatch.setenv(
        "SYNTHETIC_ISSUER_MACHINE_CLIENTS", '{"m1": "machine-secret-value-01"}'
    )  # pragma: allowlist secret
    monkeypatch.setenv("SYNTHETIC_ISSUER_REDIRECT_URIS", "http://localhost:3000/auth/callback")
    s = IssuerSettings(_env_file=None)
    assert s.synthetic_issuer_machine_clients == {
        "m1": "machine-secret-value-01"
    }  # pragma: allowlist secret
    assert s.synthetic_issuer_redirect_uris == ["http://localhost:3000/auth/callback"]


async def test_basic_auth_credentials_are_form_urldecoded(tmp_path: Path) -> None:
    """RFC 6749 §2.3.1: clients form-urlencode id/secret inside HTTP Basic (e.g. '-' -> %2D)."""
    app = create_issuer_app(_settings(tmp_path))
    from urllib.parse import quote

    def enc(v: str) -> str:
        return quote(v, safe="").replace("-", "%2D")

    basic = base64.b64encode(f"{enc('m1')}:{enc('machine-secret-value-01')}".encode()).decode()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://i") as c:
        r = await c.post(
            "/token",
            data={"grant_type": "client_credentials"},
            headers={"Authorization": f"Basic {basic}"},
        )
    assert r.status_code == 200

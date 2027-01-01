"""Covers AC-F002-027 / TC-F002-027: the API refuses to boot on missing, malformed or equal
ADR-018 keys, and while the retired AUTH_MACHINE_CLIENTS is still set (D-14). The variable is
named; its value is never echoed. Ephemeral key material only."""

from __future__ import annotations

import base64
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.process
SECRET = "SENTINEL-7f3c"  # pragma: allowlist secret


def _key(key_id: str) -> str:
    return f"{key_id}:" + base64.b64encode(os.urandom(32)).decode()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


GOOD_KEK, GOOD_HMAC = _key("test-kek"), _key("test-hmac")
SHORT = "test-kek:" + base64.b64encode(os.urandom(16)).decode()
VARIANTS: dict[str, tuple[dict[str, str], str]] = {
    "kek_missing": ({"CONTEXT_KEK": ""}, "context_kek"),
    "hmac_missing": ({"DEDUPE_HMAC_KEY": ""}, "dedupe_hmac_key"),
    "kek_malformed": ({"CONTEXT_KEK": f"no-colon-{SECRET}"}, "context_kek"),
    "kek_short": ({"CONTEXT_KEK": SHORT}, "context_kek"),
    "keys_equal": ({"DEDUPE_HMAC_KEY": GOOD_KEK}, "dedupe_hmac_key"),
    "machine_clients_set": (
        {"AUTH_MACHINE_CLIENTS": '{"synthetic-source-client":"SYNTH_SOURCE"}'},
        "auth_machine_clients",
    ),
}


@pytest.mark.parametrize("variant", sorted(VARIANTS))
def test_api_refuses_to_boot_cp02(variant: str, tmp_path: Path) -> None:
    extra, field = VARIANTS[variant]
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("APP_", "AUTH_"))}
    env.update(
        {
            "APP_ENV": "local",
            "APP_DATABASE_URL": f"postgresql+psycopg://u:{SECRET}@localhost:5432/callbacksurvey",
            "ORGANISATION_CODE": "SYNTH_ORG",
            "AUTH_AUDIENCE": "callbacksurvey-api",
            "AUTH_ISSUER": "http://127.0.0.1:8090",
            "AUTH_SYNTHETIC_ENABLED": "true",
            "CONTEXT_KEK": GOOD_KEK,
            "DEDUPE_HMAC_KEY": GOOD_HMAC,
            "API_PORT": str(port),
        }
    )
    env.update(extra)
    proc = subprocess.run(
        [sys.executable, "-m", "callbacksurvey.cli", "serve"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    output = proc.stderr + proc.stdout
    assert proc.returncode == 78, output
    assert "CONFIG_INVALID" in proc.stderr
    assert field in proc.stderr
    for secret in (SECRET, GOOD_KEK.split(":")[1], GOOD_HMAC.split(":")[1], SHORT.split(":")[1]):
        assert secret not in output
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", port)) != 0

"""Covers AC-F001-011 (API process) / TC-F001-011: non-zero exit before binding a port."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.process
SECRET = "SENTINEL-7f3c"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _env(**extra: str) -> dict[str, str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith(("APP_", "AUTH_"))}
    base.update(
        {
            "APP_ENV": "production",
            "APP_DATABASE_URL": f"postgresql+psycopg://u:{SECRET}@localhost:5432/callbacksurvey",
            "ORGANISATION_CODE": "SYNTH_ORG",
            "AUTH_AUDIENCE": "callbacksurvey-api",
            "AUTH_ISSUER": "https://idp.example.invalid",
            "AUTH_SYNTHETIC_ENABLED": "false",
        }
    )
    base.update(extra)
    return base


VARIANTS = {
    "synthetic_enabled": {"AUTH_SYNTHETIC_ENABLED": "true"},
    "synthetic_issuer_trusted": {"AUTH_ISSUER": "http://127.0.0.1:8090"},
    "secret_missing": {"APP_DATABASE_URL": ""},
}


@pytest.mark.parametrize("variant", sorted(VARIANTS))
def test_api_refuses_to_boot(variant: str, tmp_path: Path) -> None:
    port = _free_port()
    env = _env(API_PORT=str(port), **VARIANTS[variant])
    proc = subprocess.run(
        [sys.executable, "-m", "callbacksurvey.cli", "serve"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 78, proc.stderr
    assert "CONFIG_INVALID" in proc.stderr
    assert "system.config_rejected" in proc.stderr
    assert SECRET not in proc.stderr + proc.stdout
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", port)) != 0  # port never bound

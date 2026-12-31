"""Covers AC-F001-010 (unavailable test database fails, never skips) / TC-F001-010."""

from __future__ import annotations

import os
import socket
import subprocess
import sys

import pytest

from tests.support import testdb

pytestmark = pytest.mark.process


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_unavailable_database_fails_not_skips() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("APP_", "AUTH_", "PG"))}
    env.update(
        {
            "APP_ENV": "local",
            "APP_DATABASE_URL": f"postgresql+psycopg://u:p@127.0.0.1:{_closed_port()}/Call360_db",
            "ORGANISATION_CODE": "SYNTH_ORG",
            "AUTH_ISSUER": "http://127.0.0.1:8090",
            "AUTH_AUDIENCE": "callbacksurvey-api",
        }
    )
    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/integration/db/test_isolation.py::test_connected_to_validated_test_database",
        ],
        cwd=testdb.BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    out = r.stdout + r.stderr
    assert r.returncode != 0
    assert "unavailable" in out
    assert "skipped" not in out.lower()
    assert ":p@" not in out

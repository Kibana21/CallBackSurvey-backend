"""Validated test-schema access for tests (ADR-016 amended; AC-F001-010).

- Same APP_DATABASE_URL (preserved); search_path pinned to `callbacksurvey_test`.
- Unavailable database or missing test schema => hard failure (never skip).
- A session-level advisory lock serialises all database test runs.
- `controlled_cleanup` is the only destructive helper; it re-verifies the destination first.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from pydantic import SecretStr

from callbacksurvey.core import testdb_ops
from callbacksurvey.core.config import AppEnv, ConfigurationError, Settings, load_settings
from callbacksurvey.core.dbtarget import (
    DatabaseTarget,
    resolve_database_target,
)

ADVISORY_LOCK_KEY = 0x0CB5_7E57  # fixed CallBackSurvey test-run key
BACKEND_ROOT = Path(__file__).resolve().parents[2]


class TestDatabaseUnavailableError(RuntimeError):
    pass


def test_settings() -> Settings:
    """Developer configuration (env or .env.local), forced into test mode."""
    try:
        base = load_settings()
    except ConfigurationError as exc:
        raise TestDatabaseUnavailableError(
            "APP_DATABASE_URL and related settings are required for database tests "
            "(set them in .env.local): " + ", ".join(exc.fields)
        ) from None
    # Tests never use the developer's keys or the retired machine-client map (D-14, ADR-018).
    from tests.support.settings import EPHEMERAL_HMAC, EPHEMERAL_KEK

    return base.model_copy(
        update={
            "app_env": AppEnv.TEST,
            "auth_machine_clients": None,
            "context_kek": SecretStr(EPHEMERAL_KEK),
            "dedupe_hmac_key": SecretStr(EPHEMERAL_HMAC),
        }
    )


def test_target(settings: Settings) -> DatabaseTarget:
    return resolve_database_target(settings.app_database_url.get_secret_value(), test_mode=True)


def alembic(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "APP_ENV": "test"}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


existing_tables = testdb_ops.existing_tables
controlled_cleanup = testdb_ops.controlled_cleanup

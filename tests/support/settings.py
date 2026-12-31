"""Settings factory for tests that never reads the developer's .env.local."""

from __future__ import annotations

from typing import Any

from callbacksurvey.core.config import Settings

PLACEHOLDER_DB = "postgresql+psycopg://user:placeholder@localhost:5432/callbacksurvey"


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": "test",
        "app_database_url": PLACEHOLDER_DB,
        "organisation_code": "SYNTH_ORG",
        "auth_issuer": "http://127.0.0.1:8090",
        "auth_audience": "callbacksurvey-api",
        "auth_synthetic_enabled": True,
        "auth_machine_clients": {"synthetic-source-client": "SYNTH_SOURCE"},
        "log_level": "INFO",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)

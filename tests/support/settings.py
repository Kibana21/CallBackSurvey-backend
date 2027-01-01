"""Settings factory for tests that never reads the developer's .env.local."""

from __future__ import annotations

from typing import Any

from callbacksurvey.core.config import Settings, ephemeral_key

PLACEHOLDER_DB = "postgresql+psycopg://user:placeholder@localhost:5432/callbacksurvey"
# Ephemeral per-run keys (ADR-018): random, in memory, never the developer's keys.
EPHEMERAL_KEK = ephemeral_key("test-kek")
EPHEMERAL_HMAC = ephemeral_key("test-hmac")


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": "test",
        "app_database_url": PLACEHOLDER_DB,
        "organisation_code": "SYNTH_ORG",
        "auth_issuer": "http://127.0.0.1:8090",
        "auth_audience": "callbacksurvey-api",
        "auth_synthetic_enabled": True,
        "context_kek": EPHEMERAL_KEK,
        "dedupe_hmac_key": EPHEMERAL_HMAC,
        "log_level": "INFO",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)

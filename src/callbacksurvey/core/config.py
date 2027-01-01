"""Typed, fail-closed configuration (FR-SEC-003, AC-F001-011; ADR-012/015/016).

Validation errors never include submitted values, so secrets cannot leak through
boot failures.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
SYNTHETIC_ENVIRONMENTS = frozenset({"local", "test"})


class AppEnv(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class Settings(BaseSettings):
    """Process configuration. Unknown APP_ENV values are rejected."""

    model_config = SettingsConfigDict(
        env_file=(".env.local",),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: AppEnv
    app_database_url: SecretStr
    organisation_code: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    auth_issuer: str = Field(min_length=1)
    auth_audience: str = Field(min_length=1)
    auth_jwks_url: str | None = None
    auth_synthetic_enabled: bool = False
    auth_groups_claim: str = "groups"
    # Retired in CP-02 (P-05, D-14): machine identities are bound in the source registry. Kept only
    # so that the API can refuse to boot while it is still configured (see `api_runtime_errors`).
    auth_machine_clients: str | None = None
    # Positive staff identification: access tokens must be issued to one of these clients.
    auth_staff_clients: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["callbacksurvey-bff"]
    )
    auth_leeway_seconds: int = Field(default=60, ge=0, le=300)
    rate_limit_per_minute: int = Field(default=300, ge=1)
    audit_checkpoint_every: int = Field(default=1000, ge=1)
    token_rejection_audit_per_minute: int = Field(default=1, ge=1)
    log_level: str = "INFO"
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8001, ge=1, le=65535)
    # ADR-018 keys, format `<key_id>:<base64 of 32 bytes>`. Required by the API (not by the CLI).
    context_kek: SecretStr | None = None
    dedupe_hmac_key: SecretStr | None = None
    callbacksurvey_specs_path: str = "../CallBackSurvey-specs"

    @field_validator("context_kek", "dedupe_hmac_key", mode="before")
    @classmethod
    def _blank_key_is_unset(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("context_kek", "dedupe_hmac_key", mode="after")
    @classmethod
    def _key_format(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            parse_key(value.get_secret_value())  # ValueError; the value is never echoed
        return value

    @field_validator("auth_staff_clients", mode="before")
    @classmethod
    def _parse_staff_clients(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [v.strip() for v in value.split(",") if v.strip()]
        return value

    @property
    def synthetic_allowed(self) -> bool:
        return AppEnv(self.app_env).value in SYNTHETIC_ENVIRONMENTS

    @property
    def is_local_or_test(self) -> bool:
        return self.synthetic_allowed

    @model_validator(mode="after")
    def _fail_closed(self) -> Settings:
        if not self.app_database_url.get_secret_value().strip():
            raise ValueError("APP_DATABASE_URL is required")
        if self.synthetic_allowed:
            return self
        # Non-local/test environments: refuse synthetic authentication in any form.
        if self.auth_synthetic_enabled:
            raise ValueError("synthetic authentication is not permitted in this environment")
        issuer_host = (urlsplit(self.auth_issuer).hostname or "").lower()
        if issuer_host in LOOPBACK_HOSTS or not self.auth_issuer.startswith("https://"):
            raise ValueError("a synthetic or non-HTTPS issuer is not trusted in this environment")
        return self


KEY_ID_PATTERN = re.compile(r"^[a-z0-9-]{1,32}$")


def parse_key(raw: str) -> tuple[str, bytes]:
    """Parse `<key_id>:<base64 32 bytes>` (ADR-018). Errors never include the value."""
    key_id, sep, b64 = raw.strip().partition(":")
    if not sep or not KEY_ID_PATTERN.fullmatch(key_id):
        raise ValueError("key must be formatted <key_id>:<base64>")
    try:
        material = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("key material is not valid base64") from None
    if len(material) != 32:
        raise ValueError("key material must be exactly 32 bytes")
    return key_id, material


def ephemeral_key(key_id: str) -> str:
    """Random in-memory key in the ADR-018 format, for automated tests only (never persisted)."""
    return f"{key_id}:" + base64.b64encode(os.urandom(32)).decode()


def api_runtime_errors(settings: Settings) -> list[str]:
    """Extra fail-closed checks for serving the API (AC-F002-027). Field names only."""
    errors: list[str] = []
    if settings.auth_machine_clients is not None and settings.auth_machine_clients.strip():
        errors.append("auth_machine_clients:retired_remove_setting")
    if settings.context_kek is None:
        errors.append("context_kek:missing")
    if settings.dedupe_hmac_key is None:
        errors.append("dedupe_hmac_key:missing")
    if settings.context_kek is not None and settings.dedupe_hmac_key is not None:
        kek_id, kek = parse_key(settings.context_kek.get_secret_value())
        hmac_id, hmac_key = parse_key(settings.dedupe_hmac_key.get_secret_value())
        if kek == hmac_key or kek_id == hmac_id:
            errors.append("dedupe_hmac_key:must_differ_from_context_kek")
    return errors


class ConfigurationError(Exception):
    """Raised with safe field names only."""

    def __init__(self, fields: list[str]) -> None:
        super().__init__("invalid configuration")
        self.fields = fields


def safe_error_fields(exc: ValidationError) -> list[str]:
    """Return field locations and error types without input values."""
    out: list[str] = []
    for err in exc.errors(include_input=False, include_url=False, include_context=False):
        loc = ".".join(str(p) for p in err.get("loc", ())) or "settings"
        out.append(f"{loc}:{err.get('type', 'invalid')}")
    return out


def load_settings(**overrides: Any) -> Settings:
    try:
        return Settings(**overrides)
    except ValidationError as exc:
        raise ConfigurationError(safe_error_fields(exc)) from None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()

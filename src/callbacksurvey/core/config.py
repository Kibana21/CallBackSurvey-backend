"""Typed, fail-closed configuration (FR-SEC-003, AC-F001-011; ADR-012/015/016).

Validation errors never include submitted values, so secrets cannot leak through
boot failures.
"""

from __future__ import annotations

import json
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
    auth_machine_clients: Annotated[dict[str, str], NoDecode] = Field(default_factory=dict)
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
    api_port: int = Field(default=8000, ge=1, le=65535)
    callbacksurvey_specs_path: str = "../CallBackSurvey-specs"

    @field_validator("auth_machine_clients", mode="before")
    @classmethod
    def _parse_machine_clients(cls, value: Any) -> Any:
        if isinstance(value, str):
            parsed = json.loads(value) if value.strip() else {}
            if not isinstance(parsed, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in parsed.items()
            ):
                raise ValueError("must be a JSON object of client_id to source code")
            return parsed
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
        if set(self.auth_staff_clients) & set(self.auth_machine_clients):
            raise ValueError("a client cannot be both a staff and a machine client")
        if self.synthetic_allowed:
            return self
        # Non-local/test environments: refuse synthetic authentication in any form.
        if self.auth_synthetic_enabled:
            raise ValueError("synthetic authentication is not permitted in this environment")
        issuer_host = (urlsplit(self.auth_issuer).hostname or "").lower()
        if issuer_host in LOOPBACK_HOSTS or not self.auth_issuer.startswith("https://"):
            raise ValueError("a synthetic or non-HTTPS issuer is not trusted in this environment")
        return self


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

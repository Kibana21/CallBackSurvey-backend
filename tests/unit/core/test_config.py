"""Covers AC-F001-011 (API configuration part) / TC-F001-011."""

from __future__ import annotations

import pytest

from callbacksurvey.core.config import ConfigurationError, api_runtime_errors, load_settings
from tests.support.settings import PLACEHOLDER_DB, make_settings

BASE = {
    "app_database_url": PLACEHOLDER_DB,
    "organisation_code": "SYNTH_ORG",
    "auth_audience": "callbacksurvey-api",
    "_env_file": None,
}


@pytest.mark.parametrize("env", ["local", "test"])
def test_synthetic_allowed_in_local_and_test(env: str) -> None:
    s = make_settings(app_env=env, auth_synthetic_enabled=True)
    assert s.synthetic_allowed


@pytest.mark.parametrize("env", ["staging", "production"])
@pytest.mark.parametrize(
    ("issuer", "synthetic"),
    [
        ("https://idp.example.invalid", True),  # synthetic auth enabled
        ("http://127.0.0.1:8090", False),  # synthetic issuer trusted
        ("http://idp.example.invalid", False),  # non-HTTPS issuer
    ],
)
def test_non_local_environments_refuse_synthetic(env: str, issuer: str, synthetic: bool) -> None:
    with pytest.raises(ConfigurationError) as exc:
        load_settings(app_env=env, auth_issuer=issuer, auth_synthetic_enabled=synthetic, **BASE)
    assert exc.value.fields  # field names only


def test_production_valid_configuration_accepted() -> None:
    s = load_settings(
        app_env="production",
        auth_issuer="https://idp.example.invalid",
        auth_synthetic_enabled=False,
        **BASE,
    )
    assert not s.synthetic_allowed


def test_missing_database_url_rejected_without_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_DATABASE_URL", raising=False)
    with pytest.raises(ConfigurationError) as exc:
        load_settings(
            app_env="production",
            auth_issuer="https://idp.example.invalid",
            organisation_code="SYNTH_ORG",
            auth_audience="a",
            _env_file=None,
        )
    assert any(f.startswith("app_database_url") for f in exc.value.fields)


def test_unknown_app_env_rejected() -> None:
    with pytest.raises(ConfigurationError):
        load_settings(app_env="prod", auth_issuer="https://x.invalid", **BASE)


def test_error_fields_never_contain_secret_values() -> None:
    secret = "SENTINEL-7f3c"
    with pytest.raises(ConfigurationError) as exc:
        load_settings(
            app_env="production",
            auth_issuer="http://127.0.0.1:8090",
            auth_synthetic_enabled=True,
            app_database_url=f"postgresql+psycopg://u:{secret}@localhost/x",
            organisation_code="SYNTH_ORG",
            auth_audience="a",
            _env_file=None,
        )
    assert secret not in " ".join(exc.value.fields)
    assert secret not in str(exc.value)


def test_retired_machine_clients_refused_for_api() -> None:
    """AC-F002-027 / D-14: AUTH_MACHINE_CLIENTS is retired; the API refuses while it is set."""
    s = make_settings(auth_machine_clients='{"c1": "SRC"}')
    assert "auth_machine_clients:retired_remove_setting" in api_runtime_errors(s)
    assert api_runtime_errors(make_settings()) == []

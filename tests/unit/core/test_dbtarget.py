"""Covers AC-F001-010 (destination guards without connecting) / TC-F001-010."""

from __future__ import annotations

from pathlib import Path

import pytest

from callbacksurvey.core.dbtarget import (
    DEV_SCHEMA,
    TEST_SCHEMA,
    DatabaseTargetError,
    check_identity,
    require_test_target,
    resolve_database_target,
)

DEV = (
    "postgresql+psycopg://Call360_db_user:placeholder@localhost:5432/"  # pragma: allowlist secret
    "Call360_db"
)


def test_dev_target_uses_url_database_and_dev_schema() -> None:
    t = resolve_database_target(DEV, test_mode=False, env={})
    assert (t.database, t.schema, t.is_test) == ("Call360_db", DEV_SCHEMA, False)
    assert t.connect_options == "-c search_path=callbacksurvey"


def test_test_target_same_url_test_schema() -> None:
    t = resolve_database_target(DEV, test_mode=True, env={})
    assert (t.database, t.schema, t.is_test) == ("Call360_db", TEST_SCHEMA, True)
    assert t.url.username == "Call360_db_user"
    assert t.url.host == "localhost"
    assert t.connect_options == "-c search_path=callbacksurvey_test"


@pytest.mark.parametrize(
    ("url", "env"),
    [
        ("postgresql+psycopg://u:p@db.example.invalid:5432/Call360_db", {}),  # non-local host
        ("postgresql+psycopg://u:p@localhost:5432/Call360_db?host=10.0.0.5", {}),
        ("postgresql+psycopg://u:p@localhost:5432/Call360_db?dbname=other", {}),
        ("postgresql+psycopg://u:p@localhost:5432/Call360_db?hostaddr=10.0.0.5", {}),
        ("postgresql+psycopg://u:p@localhost:5432/Call360_db?service=prod", {}),
        (
            "postgresql+psycopg://u:p@localhost:5432/Call360_db?options=-csearch_path%3Dcallbacksurvey",
            {},
        ),
        (DEV, {"PGHOSTADDR": "10.0.0.5"}),
        (DEV, {"PGSERVICE": "prod"}),
        ("postgresql://u:p@localhost:5432/Call360_db", {}),  # wrong driver
        ("postgresql+psycopg://u:p@/Call360_db", {}),  # no explicit host
    ],
)
def test_guard_refuses_unsafe_destinations(url: str, env: dict[str, str]) -> None:
    with pytest.raises(DatabaseTargetError) as exc:
        resolve_database_target(url, test_mode=True, env=env)
    assert "placeholder" not in str(exc.value)
    assert ":p@" not in str(exc.value)


@pytest.mark.parametrize(
    "row",
    [
        ("Call360_db", "callbacksurvey", "127.0.0.1", 150000),  # dev schema, not test schema
        ("Call360_db", None, "127.0.0.1", 150000),  # test schema missing (not provisioned)
        ("other_db", "callbacksurvey_test", "127.0.0.1", 150000),  # wrong database
        ("Call360_db", "callbacksurvey_test", "10.1.2.3", 150000),  # non-local server
        ("Call360_db", "callbacksurvey_test", "127.0.0.1", 130000),  # unsupported version
    ],
)
def test_identity_check_refuses_mismatch(row: tuple[str, str | None, str, int]) -> None:
    target = resolve_database_target(DEV, test_mode=True, env={})
    with pytest.raises(DatabaseTargetError):
        check_identity(row, target)


def test_identity_check_accepts_validated_test_schema() -> None:
    target = resolve_database_target(DEV, test_mode=True, env={})
    check_identity(("Call360_db", "callbacksurvey_test", "127.0.0.1", 150004), target)


def test_destructive_operations_require_test_target() -> None:
    with pytest.raises(DatabaseTargetError):
        require_test_target(resolve_database_target(DEV, test_mode=False, env={}))
    require_test_target(resolve_database_target(DEV, test_mode=True, env={}))


def test_code_never_creates_or_drops_databases_or_schemas() -> None:
    root = Path(__file__).resolve().parents[3]
    needles = [
        "CREATE " + "DATABASE",
        "DROP " + "DATABASE",
        "CREATE " + "SCHEMA",
        "DROP " + "SCHEMA",
    ]
    hits = [
        str(p)
        for d in ("src", "tests", "migrations", "scripts", "tools")
        for p in (root / d).rglob("*.py")
        if any(n in p.read_text().upper() for n in needles)
    ]
    assert hits == []

"""Database destination resolution and safety guards (ADR-016 as amended 31 Dec 2026).

- `APP_DATABASE_URL` (e.g. .../Call360_db) is preserved unchanged and is the single source of
  connectivity. The database name is taken from it.
- Application schema is fixed: `callbacksurvey` (development), `callbacksurvey_test` (tests).
  Every connection pins `search_path` to exactly that one schema; nothing is created in `public`.
- The application never creates databases or schemas; both schemas are provisioned by the owner.
- Destructive test operations (migrations, downgrades, cleanup, trigger changes) must first call
  `assert_connected_to_test_target` on the live connection.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from sqlalchemy import URL, make_url, text

DEV_SCHEMA = "callbacksurvey"
TEST_SCHEMA = "callbacksurvey_test"
EXPECTED_DRIVER = "postgresql+psycopg"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
LOOPBACK_SERVER_ADDRS = frozenset({"127.0.0.1", "::1"})
# libpq parameters that could redirect the connection or override the pinned search_path.
FORBIDDEN_QUERY_KEYS = frozenset(
    {
        "host",
        "hostaddr",
        "port",
        "dbname",
        "service",
        "servicefile",
        "target_session_attrs",
        "options",
    }
)
# libpq environment variables that can redirect destination resolution.
FORBIDDEN_ENV_VARS = ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE")


class DatabaseTargetError(Exception):
    """Raised with a safe message (never contains credentials)."""


@dataclass(frozen=True)
class DatabaseTarget:
    url: URL
    database: str
    schema: str
    host: str
    port: int
    is_test: bool

    @property
    def connect_options(self) -> str:
        return f"-c search_path={self.schema}"

    def safe_description(self) -> str:
        return f"{self.database}/{self.schema}@{self.host}:{self.port}"


def _parse(raw: str) -> URL:
    try:
        url = make_url(raw)
    except Exception:
        raise DatabaseTargetError("APP_DATABASE_URL is not a valid database URL") from None
    if url.drivername != EXPECTED_DRIVER:
        raise DatabaseTargetError(f"APP_DATABASE_URL must use the {EXPECTED_DRIVER} driver")
    if not url.host or not url.database:
        raise DatabaseTargetError("APP_DATABASE_URL must include an explicit host and database")
    bad = sorted(k for k in url.query if k.lower() in FORBIDDEN_QUERY_KEYS)
    if bad:
        raise DatabaseTargetError(
            "connection parameters that can override the destination or schema are not "
            "allowed: " + ", ".join(bad)
        )
    return url


def resolve_database_target(
    app_database_url: str, *, test_mode: bool, env: dict[str, str] | None = None
) -> DatabaseTarget:
    url = _parse(app_database_url)
    schema = TEST_SCHEMA if test_mode else DEV_SCHEMA
    if test_mode:
        environ = os.environ if env is None else env
        if (url.host or "").strip("[]").lower() not in LOOPBACK_HOSTS:
            raise DatabaseTargetError("test database host must be local (localhost/127.0.0.1/::1)")
        present = [v for v in FORBIDDEN_ENV_VARS if environ.get(v)]
        if present:
            raise DatabaseTargetError(
                "environment variables that can redirect libpq are set: " + ", ".join(present)
            )
    return DatabaseTarget(
        url, url.database or "", schema, url.host or "", url.port or 5432, test_mode
    )


IDENTITY_SQL = text(
    "SELECT current_database() AS db, current_schema() AS schema, "
    "host(inet_server_addr()) AS addr, "
    "current_setting('server_version_num')::int AS version_num"
)


def check_identity(row: Any, target: DatabaseTarget) -> None:
    """Validate an IDENTITY_SQL result row against the resolved target."""
    db, schema, addr, version = row[0], row[1], row[2], int(row[3])
    if version < 140000:
        raise DatabaseTargetError("PostgreSQL 14 or later is required")
    if db != target.database:
        raise DatabaseTargetError("connected database does not match APP_DATABASE_URL")
    if schema is None:
        raise DatabaseTargetError(
            f"schema {target.schema} does not exist; it must be provisioned manually"
        )
    if schema != target.schema:
        raise DatabaseTargetError(f"effective schema is not {target.schema}")
    if target.is_test:
        if schema != TEST_SCHEMA:
            raise DatabaseTargetError("connected schema is not the validated test schema")
        if addr is not None and addr not in LOOPBACK_SERVER_ADDRS:
            raise DatabaseTargetError("connected server address is not local")


def assert_connected_to_target(sync_connection: Any, target: DatabaseTarget) -> None:
    check_identity(sync_connection.execute(IDENTITY_SQL).one(), target)


async def assert_connected_to_target_async(async_connection: Any, target: DatabaseTarget) -> None:
    result = await async_connection.execute(IDENTITY_SQL)
    check_identity(result.one(), target)


def require_test_target(target: DatabaseTarget) -> None:
    if not target.is_test or target.schema != TEST_SCHEMA:
        raise DatabaseTargetError("operation permitted only on the validated test schema")

"""Alembic environment (ADR-016).

- Uses APP_DATABASE_URL with search_path pinned to `callbacksurvey` (APP_ENV=test: `callbacksurvey_test`).
- `downgrade` is refused before connecting unless the target is the validated test schema,
  and re-checked on the live connection.
- current_database()/current_schema() are verified before running any migration.
"""

from __future__ import annotations

import sys
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from callbacksurvey.core.config import ConfigurationError, load_settings
from callbacksurvey.core.db import connect_args
from callbacksurvey.core.dbtarget import (
    DatabaseTargetError,
    assert_connected_to_target,
    resolve_database_target,
)
from callbacksurvey.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)
target_metadata = Base.metadata


def _is_downgrade() -> bool:
    cmd = getattr(config.cmd_opts, "cmd", None)
    fn = cmd[0] if isinstance(cmd, tuple) and cmd else None
    return getattr(fn, "__name__", "") == "downgrade"


def _fail(message: str) -> None:
    sys.stderr.write(f"migration refused: {message}\n")
    raise SystemExit(2)


def run_migrations_online() -> None:
    try:
        settings = load_settings()
    except ConfigurationError as exc:
        _fail("invalid configuration: " + ", ".join(exc.fields))
        return
    try:
        target = resolve_database_target(
            settings.app_database_url.get_secret_value(), test_mode=settings.app_env == "test"
        )
    except DatabaseTargetError as exc:
        _fail(str(exc))
        return
    if _is_downgrade() and not target.is_test:
        _fail("downgrade is permitted only on the validated callbacksurvey_test schema")
    engine = create_engine(target.url, poolclass=pool.NullPool, connect_args=connect_args(target))
    with engine.connect() as connection:
        try:
            # Database, schema (and local server for tests) are verified before any DDL.
            assert_connected_to_target(connection, target)
        except DatabaseTargetError as exc:
            _fail(str(exc))
        # End the identity-check transaction; otherwise Alembic treats it as an external
        # transaction it does not own, never commits, and every migration is rolled back.
        connection.commit()
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    _fail("offline mode is not supported")
else:
    run_migrations_online()

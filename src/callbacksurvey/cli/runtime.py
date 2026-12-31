"""CLI runtime helpers: settings, database and audit writer for operator commands."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from callbacksurvey.core.config import Settings
from callbacksurvey.core.db import Database, build_engine
from callbacksurvey.core.dbtarget import resolve_database_target

T = TypeVar("T")


def run_with_db[T](settings: Settings, fn: Callable[[Database], Awaitable[T]]) -> T:
    async def _main() -> T:
        target = resolve_database_target(
            settings.app_database_url.get_secret_value(), test_mode=settings.app_env == "test"
        )
        db = Database(build_engine(target, pool_size=2, max_overflow=0), target)
        try:
            await db.verify_destination()
            return await fn(db)
        finally:
            await db.dispose()

    return asyncio.run(_main())

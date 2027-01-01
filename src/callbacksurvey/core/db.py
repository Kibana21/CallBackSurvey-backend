"""SQLAlchemy engine, sessions and unit of work (ADR-003/016)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import MetaData
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from callbacksurvey.core.dbtarget import DatabaseTarget, assert_connected_to_target_async

NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


# Sessions run in UTC so timestamptz values always round-trip as UTC (AGENTS.md §5).
BASE_OPTIONS = "-c statement_timeout=5000 -c lock_timeout=2000 -c TimeZone=UTC"


def connect_args(target: DatabaseTarget) -> dict[str, Any]:
    """Pins search_path to exactly the target schema on every connection."""
    return {"connect_timeout": 2, "options": f"{BASE_OPTIONS} {target.connect_options}"}


def build_engine(target: DatabaseTarget, **kwargs: Any) -> AsyncEngine:
    return create_async_engine(
        target.url,
        pool_pre_ping=True,
        pool_size=kwargs.pop("pool_size", 5),
        max_overflow=kwargs.pop("max_overflow", 5),
        connect_args={**connect_args(target), **kwargs.pop("connect_args", {})},
        **kwargs,
    )


class Database:
    """Session factory bound to an engine or, in tests, to one connection (savepoint mode)."""

    def __init__(self, bind: AsyncEngine | AsyncConnection, target: DatabaseTarget) -> None:
        self._bind = bind
        self.target = target

    @property
    def engine(self) -> AsyncEngine | None:
        return self._bind if isinstance(self._bind, AsyncEngine) else None

    def session(self) -> AsyncSession:
        if isinstance(self._bind, AsyncConnection):
            return AsyncSession(
                bind=self._bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
            )
        return AsyncSession(bind=self._bind, expire_on_commit=False)

    @asynccontextmanager
    async def unit_of_work(self) -> AsyncIterator[AsyncSession]:
        """One transaction: commit on success, roll back everything on error."""
        async with self.session() as session, session.begin():
            yield session

    async def verify_destination(self) -> None:
        """Validate database, schema (and, for tests, local server) on a live connection."""
        if isinstance(self._bind, AsyncEngine):
            async with self._bind.connect() as conn:
                await assert_connected_to_target_async(conn, self.target)
        else:
            await assert_connected_to_target_async(self._bind, self.target)

    async def dispose(self) -> None:
        if isinstance(self._bind, AsyncEngine):
            await self._bind.dispose()

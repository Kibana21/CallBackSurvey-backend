"""Read models for configuration authoring and governance (CP-03B): lists, history, reviews.

Queries only; every state change goes through `lifecycle`. Scope is applied in SQL for program
lists and per item for reviews, so out-of-scope items are omitted without a count leak.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, false, or_, select, true, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from callbacksurvey.modules.access.scope import Scope
from callbacksurvey.modules.configuration import lifecycle
from callbacksurvey.modules.configuration.lifecycle import PROGRAM, Located
from callbacksurvey.modules.configuration.models import (
    ConfigurationLifecycleEvent,
    ConfigurationReview,
    Program,
    ProgramVersion,
)


def program_scope_predicate(scopes: list[Scope] | None) -> ColumnElement[bool]:
    if scopes is None:
        return true()
    if not scopes:
        return false()
    parts: list[ColumnElement[bool]] = []
    for sc in scopes:
        conds: list[ColumnElement[bool]] = []
        if sc.market_codes is not None:
            conds.append(Program.market_code.in_(sc.market_codes))
        if sc.program_codes is not None:
            conds.append(Program.program_code.in_(sc.program_codes))
        parts.append(and_(*conds) if conds else true())
    return or_(*parts)


async def list_programs(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    *,
    scopes: list[Scope] | None,
    market_code: str | None,
    state: str | None,
    after: tuple[str, str] | None,
    limit: int,
) -> tuple[list[Program], bool]:
    stmt = select(Program).where(
        Program.organisation_id == organisation_id, program_scope_predicate(scopes)
    )
    if market_code is not None:
        stmt = stmt.where(Program.market_code == market_code)
    if state is not None:
        stmt = stmt.where(
            Program.id.in_(select(ProgramVersion.program_id).where(ProgramVersion.state == state))
        )
    if after is not None:
        stmt = stmt.where(tuple_(Program.program_code, Program.market_code) > after)
    rows = list(
        (
            await session.execute(
                stmt.order_by(Program.program_code, Program.market_code).limit(limit + 1)
            )
        ).scalars()
    )
    return rows[:limit], len(rows) > limit


async def list_versions(
    session: AsyncSession,
    artefact_type: str,
    parent_id: uuid.UUID,
    *,
    state: str | None,
    before_version_no: int | None,
    limit: int,
) -> tuple[list[Any], bool]:
    model: Any = lifecycle.TABLES[artefact_type][0]
    parent = getattr(model, lifecycle.TABLES[artefact_type][1])
    stmt = select(model).where(parent == parent_id)
    if state is not None:
        stmt = stmt.where(model.state == state)
    if before_version_no is not None:
        stmt = stmt.where(model.version_no < before_version_no)
    rows = list(
        (await session.execute(stmt.order_by(model.version_no.desc()).limit(limit + 1))).scalars()
    )
    return rows[:limit], len(rows) > limit


async def list_events(
    session: AsyncSession, version_id: uuid.UUID, *, after_seq: int | None, limit: int
) -> tuple[list[ConfigurationLifecycleEvent], bool]:
    stmt = select(ConfigurationLifecycleEvent).where(
        ConfigurationLifecycleEvent.version_id == version_id
    )
    if after_seq is not None:
        stmt = stmt.where(ConfigurationLifecycleEvent.seq > after_seq)
    rows = list(
        (
            await session.execute(stmt.order_by(ConfigurationLifecycleEvent.seq).limit(limit + 1))
        ).scalars()
    )
    return rows[:limit], len(rows) > limit


async def list_reviews(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    *,
    visible: Callable[[Located], bool],
    artefact_type: str | None,
    decision: str | None,
    market_code: str | None,
    before: tuple[datetime, uuid.UUID] | None,
    limit: int,
) -> tuple[list[tuple[ConfigurationReview, Located]], bool]:
    """Newest first. A release bundle appears once, as its program review."""
    out: list[tuple[ConfigurationReview, Located]] = []
    cursor = before
    while True:
        stmt = select(ConfigurationReview).where(
            ConfigurationReview.organisation_id == organisation_id,
            or_(
                ConfigurationReview.artefact_type == PROGRAM,
                ConfigurationReview.bundle_id.is_(None),
            ),
        )
        if artefact_type is not None:
            stmt = stmt.where(ConfigurationReview.artefact_type == artefact_type)
        if market_code is not None:
            stmt = stmt.where(ConfigurationReview.market_code == market_code)
        if decision == "PENDING":
            stmt = stmt.where(ConfigurationReview.decision.is_(None))
        elif decision is not None:
            stmt = stmt.where(ConfigurationReview.decision == decision)
        if cursor is not None:
            stmt = stmt.where(
                tuple_(ConfigurationReview.submitted_at, ConfigurationReview.id) < cursor
            )
        chunk = list(
            (
                await session.execute(
                    stmt.order_by(
                        ConfigurationReview.submitted_at.desc(), ConfigurationReview.id.desc()
                    ).limit(limit + 1)
                )
            ).scalars()
        )
        for review in chunk:
            cursor = (review.submitted_at, review.id)
            loc = await lifecycle.locate(
                session, organisation_id, review.artefact_type, review.version_id
            )
            if loc is not None and visible(loc):
                out.append((review, loc))
                if len(out) > limit:
                    return out[:limit], True
        if len(chunk) <= limit:
            return out, False


async def bundle_members(
    session: AsyncSession, organisation_id: uuid.UUID, review: ConfigurationReview
) -> list[tuple[ConfigurationReview, Located]]:
    """Every review of the same release bundle (the given review included), program first."""
    if review.bundle_id is None:
        return []
    rows = list(
        (
            await session.execute(
                select(ConfigurationReview)
                .where(ConfigurationReview.bundle_id == review.bundle_id)
                .order_by(ConfigurationReview.artefact_type.desc())
            )
        ).scalars()
    )
    out = []
    for r in rows:
        loc = await lifecycle.locate(session, organisation_id, r.artefact_type, r.version_id)
        if loc is not None:
            out.append((r, loc))
    return out

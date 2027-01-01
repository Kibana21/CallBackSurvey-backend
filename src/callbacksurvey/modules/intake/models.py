"""Callback request ledger: dedupe key and keyed fingerprint only, never context (ADR-018)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from callbacksurvey.core.db import Base


class CallbackRequest(Base):
    __tablename__ = "callback_requests"
    __table_args__ = (UniqueConstraint("source_id", "external_reference_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id"))
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source_systems.id"))
    external_reference_id: Mapped[str] = mapped_column(String(128))
    payload_hash: Mapped[str] = mapped_column(String(64))
    hash_key_id: Mapped[str] = mapped_column(String(32))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    correlation_id: Mapped[str] = mapped_column(String(128))

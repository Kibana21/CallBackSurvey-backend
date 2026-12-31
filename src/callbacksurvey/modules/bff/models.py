"""BFF session table (owned by the frontend BFF; schema managed here, ADR-016).

The backend never reads or writes this table; the model exists so migrations and
`alembic check` cover it.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Index, LargeBinary, String, func
from sqlalchemy.orm import Mapped, mapped_column

from callbacksurvey.core.db import Base


class BffSession(Base):
    __tablename__ = "bff_sessions"
    __table_args__ = (Index("ix_bff_sessions_absolute_expires_at", "absolute_expires_at"),)

    id_hash: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    principal_ref: Mapped[str] = mapped_column(String(256))
    display_name: Mapped[str | None] = mapped_column(String(128))
    token_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    key_id: Mapped[str] = mapped_column(String(32))
    csrf_hash: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    idle_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    absolute_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

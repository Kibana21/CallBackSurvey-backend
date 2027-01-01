"""Call attempts (schema only in CP-02; written by the test factory only, D-05).

Partial unique index enforces at most one live attempt per case (state-machines.md §2).

Revision ID: 0009
Revises: 0008
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "call_attempts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("technical_disposition", sa.String(length=32), nullable=True),
        sa.Column("conversation_disposition", sa.String(length=32), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('CREATED', 'DIALING', 'RINGING', 'CONNECTED', 'ENDING', 'ENDED', 'FAILED', 'UNKNOWN')",
            name=op.f("ck_call_attempts_status"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["callback_cases.id"], name=op.f("fk_call_attempts_case_id_callback_cases")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_call_attempts")),
        sa.UniqueConstraint(
            "case_id", "attempt_no", name=op.f("uq_call_attempts_case_id_attempt_no")
        ),
    )
    op.create_index(
        "uq_call_attempts_one_live",
        "call_attempts",
        ["case_id"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('CREATED', 'DIALING', 'RINGING', 'CONNECTED', 'ENDING', 'UNKNOWN')"
        ),
    )


def downgrade() -> None:
    # Downgrade is only permitted on the validated test database (env.py guard).
    op.drop_index(
        "uq_call_attempts_one_live",
        table_name="call_attempts",
        postgresql_where=sa.text(
            "status IN ('CREATED', 'DIALING', 'RINGING', 'CONNECTED', 'ENDING', 'UNKNOWN')"
        ),
    )
    op.drop_table("call_attempts")

"""Align the seeded description of `call.test` with what it authorises (CP-04 Milestone 2
closure item M2-F5; approved by the owner on 2 Jan 2027 as a data-only migration).

One row of the access catalogue is updated: the description and the checkpoint from which
`call.test` is enforced. It is first enforced by the Conversation Playground text simulation in
CP-04 and later by browser voice tests in CP-05. No table, column, constraint, role grant,
permission code or role is added, removed or changed. The frozen catalogue file (`seed_v1`,
applied by 0002) is not edited; the amendment is recorded in
`modules/access/catalogue_amendments.py`, and a test keeps the specification, that record and
the database identical.

Revision ID: 0014
Revises: 0013
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPDATE = sa.text(
    "UPDATE permissions SET description = :description, enforced_from_checkpoint = :checkpoint "
    "WHERE code = 'call.test'"
)
NEW = {
    "description": (
        "Start or stop authorised synthetic test conversations: text tests in the Conversation "
        "Playground from CP-04, browser test attempts from CP-05. Synthetic and test "
        "configurations only"
    ),
    "checkpoint": "CP-04",
}
OLD = {
    "description": "Start or stop authorised synthetic browser test attempts",
    "checkpoint": "CP-05",
}


def upgrade() -> None:
    op.get_bind().execute(UPDATE, NEW)


def downgrade() -> None:
    op.get_bind().execute(UPDATE, OLD)

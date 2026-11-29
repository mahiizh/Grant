"""batch 3: durable outbox claims and retry scheduling

Revision ID: d5e6f7a8b9c0
Revises: c4d5e6f7a8b9
Create Date: 2026-11-29 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d5e6f7a8b9c0"
down_revision: str | None = "c4d5e6f7a8b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ADD_COLUMNS = (
    ("outbox_events", "available_at", "TIMESTAMPTZ"),
    ("outbox_events", "locked_by", "VARCHAR(128)"),
    ("outbox_events", "locked_at", "TIMESTAMPTZ"),
)


def upgrade() -> None:
    # IF NOT EXISTS keeps this additive revision safe to re-run against a
    # database that already carries the ORM metadata.
    for table, column, definition in _ADD_COLUMNS:
        op.execute(
            sa.text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}")
        )


def downgrade() -> None:
    for table, column, _definition in reversed(_ADD_COLUMNS):
        op.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column}"))

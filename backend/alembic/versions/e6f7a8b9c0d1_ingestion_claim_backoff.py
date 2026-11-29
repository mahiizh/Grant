"""batch 3: durable ingestion job claims and retry scheduling

Revision ID: e6f7a8b9c0d1
Revises: d5e6f7a8b9c0
Create Date: 2026-11-29 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e6f7a8b9c0d1"
down_revision: str | None = "d5e6f7a8b9c0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ADD_COLUMNS = (
    ("ingestion_jobs", "retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("ingestion_jobs", "max_retries", "INTEGER NOT NULL DEFAULT 3"),
    ("ingestion_jobs", "available_at", "TIMESTAMPTZ"),
    ("ingestion_jobs", "locked_by", "VARCHAR(128)"),
    ("ingestion_jobs", "locked_at", "TIMESTAMPTZ"),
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

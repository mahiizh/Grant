"""batch 2: track entity provenance for document and conversation origins

Revision ID: c4d5e6f7a8b9
Revises: b2c3d4e5f6a7
Create Date: 2026-11-29 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c4d5e6f7a8b9"
down_revision: str | None = "b2c3d4e5f6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ADD_COLUMNS = (
    ("entities", "origin", "VARCHAR(16) NOT NULL DEFAULT 'document'"),
    ("entities", "verified", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ("entities", "source_doc", "VARCHAR(128)"),
    ("entity_mentions", "origin", "VARCHAR(16) NOT NULL DEFAULT 'document'"),
    ("entity_mentions", "verified", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ("entity_mentions", "source_doc", "VARCHAR(128)"),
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

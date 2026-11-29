"""batch 1: persist per-scope answer/entity metadata

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-11-29 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b2c3d4e5f6a7"
down_revision: str | None = "a1b2c3d4e5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ADD_COLUMNS = (
    ("queries", "acl_scope", "JSON", "{}"),
    ("answers", "evidence_ids", "JSON", "[]"),
    ("answers", "acl_scope", "JSON", "{}"),
    ("entities", "acl_scope", "JSON", "{}"),
)


def upgrade() -> None:
    # IF NOT EXISTS keeps this additive revision safe to re-run against a test
    # database that was created from the current ORM metadata.
    for table, column, column_type, default in _ADD_COLUMNS:
        op.execute(
            sa.text(
                f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} "
                f"{column_type} NOT NULL DEFAULT '{default}'"
            )
        )


def downgrade() -> None:
    for table, column, _column_type, _default in reversed(_ADD_COLUMNS):
        op.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column}"))

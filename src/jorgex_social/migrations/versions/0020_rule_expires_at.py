"""rule expires at

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-21 13:00:00.000000

An optional end for a rule: past it the rule matches nothing and the worker deactivates it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import jorgex_social.db

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("rules", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("expires_at", jorgex_social.db.UTCDateTime(length=32), nullable=True)
        )


def downgrade() -> None:
    # Without the column a rule with an end would answer past it, so every active rule that has
    # one stops now: answering less than asked is the side that can be put right.
    op.execute("UPDATE rules SET active = 0 WHERE active AND expires_at IS NOT NULL")
    with op.batch_alter_table("rules", schema=None) as batch_op:
        batch_op.drop_column("expires_at")

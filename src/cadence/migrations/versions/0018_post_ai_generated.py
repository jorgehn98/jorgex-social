"""post ai generated

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-20 12:00:00.000000

Whether a post goes out with Instagram's "AI info" label (is_ai_generated).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("posts", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("ai_generated", sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade() -> None:
    # A labelled post whose attempt is unresolved can be published again by the worker (it retries
    # an attempt that never reached media_publish), and without the column it would go out without
    # its label. There is no right answer to pick for it, so stop until it is resolved.
    unresolved = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT count(*) FROM posts "
                "WHERE ai_generated AND status IN ('publishing', 'outcome_unknown')"
            )
        )
        .scalar_one()
    )
    if unresolved:
        raise RuntimeError(
            f"{unresolved} post(s) with the AI label are publishing or outcome_unknown: "
            "let them finish or resolve them, then downgrade again."
        )
    # Without the column a scheduled post would go out without its AI label: back to draft.
    op.execute(
        "UPDATE posts SET status = 'draft', scheduled_for = NULL "
        "WHERE ai_generated AND status = 'scheduled'"
    )
    with op.batch_alter_table("posts", schema=None) as batch_op:
        batch_op.drop_column("ai_generated")

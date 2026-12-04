"""Add the probability of the suggester's answer to label proposals (#455).

`activity_label_proposals.confidence` is the probability the engine gave the
answer it chose, between 0 and 1. Rows made before this revision stay NULL.

Revision ID: b0c1d2e3f4a5
Revises: a9b0c1d2e3f4
"""

import sqlalchemy as sa
from alembic import op

revision = "b0c1d2e3f4a5"
down_revision = "a9b0c1d2e3f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "activity_label_proposals",
        sa.Column("confidence", sa.Double(), nullable=True),
    )
    op.create_check_constraint(
        op.f("activity_label_proposals_confidence_check"),
        "activity_label_proposals",
        "confidence IS NULL OR confidence BETWEEN 0 AND 1",
    )


def downgrade() -> None:
    op.drop_column("activity_label_proposals", "confidence")

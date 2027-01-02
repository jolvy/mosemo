"""Store the first record's device and sequence on timeline segments (#578).

Segments are read in the order of their first records. Keeping those sort values
on the segment means reads no longer join the originals (ADR 0022).

Revision ID: b6c7d8e9f0a1
Revises: a5b6c7d8e9f0
"""

import sqlalchemy as sa
from alembic import op

revision = "b6c7d8e9f0a1"
down_revision = "a5b6c7d8e9f0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "activity_timeline_segments",
        sa.Column("first_device_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "activity_timeline_segments",
        sa.Column("first_sequence", sa.BigInteger(), nullable=True),
    )
    op.execute(
        "UPDATE activity_timeline_segments AS segment "
        "SET first_device_id = record.device_id, first_sequence = record.sequence "
        "FROM activity_records AS record "
        "WHERE record.event_id = segment.first_event_id"
    )
    op.alter_column("activity_timeline_segments", "first_device_id", nullable=False)
    op.alter_column("activity_timeline_segments", "first_sequence", nullable=False)


def downgrade() -> None:
    op.drop_column("activity_timeline_segments", "first_sequence")
    op.drop_column("activity_timeline_segments", "first_device_id")

"""Record the activity context and app or site on label confirmations (#456).

`activity_label_confirmations.activity` is the confirmed version's activity
context and `place` its app or site, so the same activity and the same app or
site are found within labeling. The index serves the latest confirmations of
one app or site. Rows made before this revision stay NULL and are not used as
examples until they are confirmed again.

Revision ID: c1d2e3f4a5b6
Revises: b0c1d2e3f4a5
"""

import sqlalchemy as sa
from alembic import op

revision = "c1d2e3f4a5b6"
down_revision = "b0c1d2e3f4a5"
branch_labels = None
depends_on = None

INDEX = "activity_label_confirmations_account_id_place_updated_at_idx"


def upgrade() -> None:
    op.add_column(
        "activity_label_confirmations",
        sa.Column("activity", sa.Text(), nullable=True),
    )
    op.add_column(
        "activity_label_confirmations",
        sa.Column("place", sa.String(256), nullable=True),
    )
    op.create_index(
        op.f(INDEX),
        "activity_label_confirmations",
        ["account_id", "place", sa.text("updated_at DESC")],
    )


def downgrade() -> None:
    op.drop_index(op.f(INDEX), table_name="activity_label_confirmations")
    op.drop_column("activity_label_confirmations", "place")
    op.drop_column("activity_label_confirmations", "activity")

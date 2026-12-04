"""Record proposal strength, threshold and basis, and add account thresholds (#457).

`activity_label_proposals.threshold` is the account threshold when the proposal
was recorded, `strength` whether a label answer is a strong or weak suggestion
(NULL for unclassified) and `basis` what it rests on. Ready rows made before
this revision with a suggested label become `strong`; their `threshold` and
`basis` stay NULL, so they are left out of the threshold evaluation.
`label_suggestion_thresholds` holds one threshold per account.

Revision ID: d2e3f4a5b6c7
Revises: c1d2e3f4a5b6
"""

import sqlalchemy as sa
from alembic import op

revision = "d2e3f4a5b6c7"
down_revision = "c1d2e3f4a5b6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "activity_label_proposals",
        sa.Column("threshold", sa.Double(), nullable=True),
    )
    op.add_column(
        "activity_label_proposals",
        sa.Column("strength", sa.String(8), nullable=True),
    )
    op.add_column(
        "activity_label_proposals",
        sa.Column("basis", sa.String(16), nullable=True),
    )
    op.execute(
        "UPDATE activity_label_proposals SET strength = 'strong' "
        "WHERE status = 'ready' AND suggested_label_id IS NOT NULL"
    )
    op.create_check_constraint(
        op.f("activity_label_proposals_strength_check"),
        "activity_label_proposals",
        "strength IS NULL OR suggested_label_id IS NOT NULL",
    )
    op.create_table(
        "label_suggestion_thresholds",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("value", sa.Double(), nullable=False),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "value BETWEEN 0.50 AND 0.99",
            name=op.f("label_suggestion_thresholds_value_check"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("label_suggestion_thresholds_account_id_fkey"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "account_id", name=op.f("label_suggestion_thresholds_pkey")
        ),
    )


def downgrade() -> None:
    op.drop_table("label_suggestion_thresholds")
    op.drop_column("activity_label_proposals", "basis")
    op.drop_column("activity_label_proposals", "strength")
    op.drop_column("activity_label_proposals", "threshold")

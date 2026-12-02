"""Add the account deletion mark (#396).

`accounts.deleted_at` is NULL for an active account and holds the deletion
request time once the account is marked deleted. A partial index covers only
the deleted accounts. There is no production server yet, so the index is
built without CONCURRENTLY.

Revision ID: e7f8a9b0c1d2
Revises: d6e7f8a9b0c1
"""

import sqlalchemy as sa
from alembic import op

revision = "e7f8a9b0c1d2"
down_revision = "d6e7f8a9b0c1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "accounts_deleted_at_idx",
        "accounts",
        ["deleted_at"],
        postgresql_where=sa.text("deleted_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("accounts_deleted_at_idx", table_name="accounts")
    op.drop_column("accounts", "deleted_at")

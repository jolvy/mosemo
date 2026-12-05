"""Add the vector and pg_trgm extensions and activity embeddings (#480).

`label_activity_embeddings` holds one embedding per account and activity
context, unique on `(account_id, md5(activity))`. No approximate search or
trigram index is created. The downgrade drops the table but keeps the
extensions, which other objects may use.

Revision ID: e3f4a5b6c7d8
Revises: d2e3f4a5b6c7
"""

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision = "e3f4a5b6c7d8"
down_revision = "d2e3f4a5b6c7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.create_table(
        "label_activity_embeddings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("activity", sa.Text(), nullable=False),
        sa.Column("embedding", Vector(768), nullable=False),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("label_activity_embeddings_account_id_fkey"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("label_activity_embeddings_pkey")),
    )
    op.create_index(
        "label_activity_embeddings_account_id_activity_md5_key",
        "label_activity_embeddings",
        ["account_id", sa.text("md5(activity)")],
        unique=True,
    )


def downgrade() -> None:
    op.drop_table("label_activity_embeddings")

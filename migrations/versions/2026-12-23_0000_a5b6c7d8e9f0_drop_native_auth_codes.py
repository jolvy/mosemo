"""Drop native_auth_codes: authorization codes move to Redis (ADR 0020, #537).

The codes live 60 seconds, so nothing is copied. The downgrade creates the
same empty table, and codes issued meanwhile are lost.

Revision ID: a5b6c7d8e9f0
Revises: f4a5b6c7d8e9
"""

import sqlalchemy as sa
from alembic import op

revision = "a5b6c7d8e9f0"
down_revision = "f4a5b6c7d8e9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index(
        op.f("native_auth_codes_account_id_idx"),
        table_name="native_auth_codes",
    )
    op.drop_table("native_auth_codes")


def downgrade() -> None:
    op.create_table(
        "native_auth_codes",
        sa.Column("code_digest", sa.String(length=64), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("code_challenge", sa.String(length=43), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("native_auth_codes_account_id_fkey"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "code_digest",
            name=op.f("native_auth_codes_pkey"),
        ),
    )
    op.create_index(
        op.f("native_auth_codes_account_id_idx"),
        "native_auth_codes",
        ["account_id"],
        unique=False,
    )

"""Create the agent conversations, questions and answer records (#426).

`agent_questions.previous_question_id` has no foreign key: the account purge
deletes questions in batches, and a question deleted before the one that
points to it must not fail a batch. `agent_answer_records` has no conversation
or question identifier and no text column.

Revision ID: a9b0c1d2e3f4
Revises: f8a9b0c1d2e3
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a9b0c1d2e3f4"
down_revision = "f8a9b0c1d2e3"
branch_labels = None
depends_on = None

ANSWER_COLUMNS = ("answer_text", "insufficient_evidence", "evidence", "answered_at")
OUTCOMES = (
    "answered",
    "model_error",
    "timeout",
    "tool_limit",
    "query_error",
    "expired",
)


def upgrade() -> None:
    op.create_table(
        "agent_conversations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_asked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("agent_conversations_account_id_fkey"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("agent_conversations_pkey")),
    )
    op.create_index(
        "agent_conversations_account_id_last_asked_at_idx",
        "agent_conversations",
        ["account_id", "last_asked_at"],
    )

    op.create_table(
        "agent_questions",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("previous_question_id", sa.Uuid(), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("answer_text", sa.Text(), nullable=True),
        sa.Column("insufficient_evidence", sa.Boolean(), nullable=True),
        sa.Column("evidence", postgresql.JSONB(), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(status = 'answered' AND "
            + " AND ".join(f"{name} IS NOT NULL" for name in ANSWER_COLUMNS)
            + ") OR (status = 'pending' AND "
            + " AND ".join(f"{name} IS NULL" for name in ANSWER_COLUMNS)
            + ")",
            name=op.f("agent_questions_answer_check"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("agent_questions_account_id_fkey"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["agent_conversations.id"],
            name=op.f("agent_questions_conversation_id_fkey"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("account_id", "id", name=op.f("agent_questions_pkey")),
    )
    op.create_index(
        "agent_questions_pending_conversation_id_key",
        "agent_questions",
        ["conversation_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "agent_questions_conversation_id_accepted_at_idx",
        "agent_questions",
        ["conversation_id", "accepted_at"],
    )

    op.create_table(
        "agent_answer_records",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("prompt_version", sa.String(length=32), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("tool_calls", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "outcome IN (" + ", ".join(f"'{outcome}'" for outcome in OUTCOMES) + ")",
            name=op.f("agent_answer_records_outcome_check"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("agent_answer_records_account_id_fkey"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("agent_answer_records_pkey")),
    )
    op.create_index(
        "agent_answer_records_account_id_idx",
        "agent_answer_records",
        ["account_id"],
    )


def downgrade() -> None:
    op.drop_table("agent_answer_records")
    op.drop_table("agent_questions")
    op.drop_table("agent_conversations")

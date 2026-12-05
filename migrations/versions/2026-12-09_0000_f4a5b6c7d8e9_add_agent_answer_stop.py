"""Store answer stop requests and stopped answers (#503).

`agent_questions.stop_requested_at` is set only on a pending question and
`agent_questions.stopped` joins the answer columns; existing answered rows get
`stopped = false`. `agent_answer_records.outcome` allows `stopped`. The
downgrade deletes the answer records whose outcome is `stopped`, and stopped
answers lose their mark and read as ordinary answers.

Revision ID: f4a5b6c7d8e9
Revises: e3f4a5b6c7d8
"""

import sqlalchemy as sa
from alembic import op

revision = "f4a5b6c7d8e9"
down_revision = "e3f4a5b6c7d8"
branch_labels = None
depends_on = None

OLD_ANSWER_COLUMNS = (
    "answer_text",
    "insufficient_evidence",
    "evidence",
    "answered_at",
)
NEW_ANSWER_COLUMNS = (
    "answer_text",
    "stopped",
    "insufficient_evidence",
    "evidence",
    "answered_at",
)
OLD_OUTCOMES = (
    "answered",
    "model_error",
    "timeout",
    "tool_limit",
    "query_error",
    "expired",
)
NEW_OUTCOMES = (*OLD_OUTCOMES, "stopped")

ANSWER_CHECK = "agent_questions_answer_check"
STOP_REQUESTED_CHECK = "agent_questions_stop_requested_check"
OUTCOME_CHECK = "agent_answer_records_outcome_check"


def _answer_condition(columns: tuple[str, ...]) -> str:
    return (
        "(status = 'answered' AND "
        + " AND ".join(f"{name} IS NOT NULL" for name in columns)
        + ") OR (status = 'pending' AND "
        + " AND ".join(f"{name} IS NULL" for name in columns)
        + ")"
    )


def _outcome_condition(outcomes: tuple[str, ...]) -> str:
    return "outcome IN (" + ", ".join(f"'{outcome}'" for outcome in outcomes) + ")"


def _replace_checks(answer_columns: tuple[str, ...], outcomes: tuple[str, ...]) -> None:
    op.drop_constraint(op.f(ANSWER_CHECK), "agent_questions", type_="check")
    op.create_check_constraint(
        op.f(ANSWER_CHECK), "agent_questions", _answer_condition(answer_columns)
    )
    op.drop_constraint(op.f(OUTCOME_CHECK), "agent_answer_records", type_="check")
    op.create_check_constraint(
        op.f(OUTCOME_CHECK), "agent_answer_records", _outcome_condition(outcomes)
    )


def upgrade() -> None:
    op.add_column("agent_questions", sa.Column("stopped", sa.Boolean(), nullable=True))
    op.add_column(
        "agent_questions",
        sa.Column("stop_requested_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute("UPDATE agent_questions SET stopped = false WHERE status = 'answered'")
    _replace_checks(NEW_ANSWER_COLUMNS, NEW_OUTCOMES)
    op.create_check_constraint(
        op.f(STOP_REQUESTED_CHECK),
        "agent_questions",
        "status = 'pending' OR stop_requested_at IS NULL",
    )


def downgrade() -> None:
    op.execute("DELETE FROM agent_answer_records WHERE outcome = 'stopped'")
    op.drop_constraint(op.f(STOP_REQUESTED_CHECK), "agent_questions", type_="check")
    _replace_checks(OLD_ANSWER_COLUMNS, OLD_OUTCOMES)
    op.drop_column("agent_questions", "stop_requested_at")
    op.drop_column("agent_questions", "stopped")

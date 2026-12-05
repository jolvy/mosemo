from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Table,
    Text,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from mosemo.agent.domain.answer_records import AnswerOutcome, AnswerRecord
from mosemo.agent.domain.conversations import Conversation, Question, QuestionStatus
from mosemo.platform.database.persistence import ORM_METADATA, mapper_registry


def _account_id() -> Column[object]:
    return Column(
        "account_id",
        Uuid,
        ForeignKey("accounts.id", ondelete="CASCADE"),
        nullable=False,
    )


agent_conversations = Table(
    "agent_conversations",
    ORM_METADATA,
    Column("id", Uuid, primary_key=True),
    _account_id(),
    Column("title", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    # NULL until the conversation's first answer.
    Column("last_asked_at", DateTime(timezone=True), nullable=True),
    Index(
        "agent_conversations_account_id_last_asked_at_idx",
        "account_id",
        "last_asked_at",
    ),
)

ANSWER_COLUMNS = (
    "answer_text",
    "stopped",
    "insufficient_evidence",
    "evidence",
    "answered_at",
)

agent_questions = Table(
    "agent_questions",
    ORM_METADATA,
    _account_id(),
    # Made by the client; unique within the account.
    Column("id", Uuid, nullable=False),
    Column(
        "conversation_id",
        Uuid,
        ForeignKey("agent_conversations.id", ondelete="CASCADE"),
        nullable=False,
    ),
    # No foreign key: the account purge deletes questions in batches, and a
    # question deleted before the one it points from must not fail a batch.
    Column("previous_question_id", Uuid, nullable=True),
    Column("text", Text, nullable=False),
    Column(
        "status",
        # Unknown strings reach the `answer` CHECK, which rejects them.
        Enum(
            QuestionStatus,
            values_callable=lambda members: [member.value for member in members],
            native_enum=False,
            create_constraint=False,
            validate_strings=False,
            length=16,
        ),
        nullable=False,
    ),
    Column("accepted_at", DateTime(timezone=True), nullable=False),
    Column("answer_text", Text, nullable=True),
    Column("insufficient_evidence", Boolean, nullable=True),
    # None is SQL NULL, not JSON null, so a pending row meets the CHECK.
    Column("evidence", JSONB(none_as_null=True), nullable=True),
    Column("answered_at", DateTime(timezone=True), nullable=True),
    Column("stopped", Boolean, nullable=True),
    # Set while a stop is requested for a pending question.
    Column("stop_requested_at", DateTime(timezone=True), nullable=True),
    PrimaryKeyConstraint("account_id", "id"),
    CheckConstraint(
        "(status = 'answered' AND "
        + " AND ".join(f"{name} IS NOT NULL" for name in ANSWER_COLUMNS)
        + ") OR (status = 'pending' AND "
        + " AND ".join(f"{name} IS NULL" for name in ANSWER_COLUMNS)
        + ")",
        name="answer",
    ),
    CheckConstraint(
        "status = 'pending' OR stop_requested_at IS NULL", name="stop_requested"
    ),
    # One question in answer making per conversation.
    Index(
        "agent_questions_pending_conversation_id_key",
        "conversation_id",
        unique=True,
        postgresql_where=text("status = 'pending'"),
    ),
    Index(
        "agent_questions_conversation_id_accepted_at_idx",
        "conversation_id",
        "accepted_at",
    ),
)

agent_answer_records = Table(
    "agent_answer_records",
    ORM_METADATA,
    Column("id", Uuid, primary_key=True),
    _account_id(),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column(
        "outcome",
        Enum(
            AnswerOutcome,
            values_callable=lambda members: [member.value for member in members],
            native_enum=False,
            create_constraint=False,
            validate_strings=True,
            length=16,
        ),
        nullable=False,
    ),
    # These five are NULL when no answer was made.
    Column("model", Text, nullable=True),
    Column("prompt_version", String(32), nullable=True),
    Column("input_tokens", Integer, nullable=True),
    Column("output_tokens", Integer, nullable=True),
    Column("cache_read_tokens", Integer, nullable=True),
    Column("duration_ms", Integer, nullable=False),
    Column("tool_calls", Integer, nullable=False),
    CheckConstraint(
        "outcome IN ("
        + ", ".join(f"'{outcome.value}'" for outcome in AnswerOutcome)
        + ")",
        name="outcome",
    ),
    Index("agent_answer_records_account_id_idx", "account_id"),
)


def map_tables() -> None:
    """Map the agent entities to their tables once per process."""
    mapped = {mapper.class_ for mapper in mapper_registry.mappers}
    if AnswerRecord not in mapped:
        mapper_registry.map_imperatively(AnswerRecord, agent_answer_records)
    if Question not in mapped:
        mapper_registry.map_imperatively(Question, agent_questions)
    if Conversation not in mapped:
        # The aggregate loads and saves its questions as a whole (ADR 0013).
        mapper_registry.map_imperatively(
            Conversation,
            agent_conversations,
            properties={
                "questions": relationship(
                    Question,
                    order_by=agent_questions.c.accepted_at,
                    cascade="all, delete-orphan",
                    passive_deletes=True,
                    lazy="selectin",
                )
            },
        )

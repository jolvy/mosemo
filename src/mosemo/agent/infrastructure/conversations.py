from datetime import datetime
from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import make_transient_to_detached

from mosemo.agent.domain.conversations import (
    Conversation,
    ConversationSummary,
    QuestionStatus,
)
from mosemo.agent.infrastructure.tables import agent_conversations, agent_questions


class ConversationRepository:
    async def find(
        self, db_session: AsyncSession, *, account_id: UUID, conversation_id: UUID
    ) -> Conversation | None:
        """The account's conversation without a lock, for a read-only snapshot."""
        return await db_session.scalar(
            select(Conversation).where(
                agent_conversations.c.account_id == account_id,
                agent_conversations.c.id == conversation_id,
            )
        )

    async def find_locked(
        self, db_session: AsyncSession, *, account_id: UUID, conversation_id: UUID
    ) -> Conversation | None:
        """The account's conversation, locked `FOR UPDATE` until the transaction
        ends."""
        return await db_session.scalar(
            select(Conversation)
            .where(
                agent_conversations.c.account_id == account_id,
                agent_conversations.c.id == conversation_id,
            )
            .with_for_update()
        )

    async def find_locked_by_question(
        self, db_session: AsyncSession, *, account_id: UUID, question_id: UUID
    ) -> Conversation | None:
        """The conversation holding the account's question, locked `FOR UPDATE`
        until the transaction ends."""
        return await db_session.scalar(
            select(Conversation)
            .join(
                agent_questions,
                agent_questions.c.conversation_id == agent_conversations.c.id,
            )
            .where(
                agent_questions.c.account_id == account_id,
                agent_questions.c.id == question_id,
            )
            .with_for_update(of=agent_conversations)
        )

    async def add_pending(
        self, db_session: AsyncSession, conversation: Conversation
    ) -> bool:
        """Save the conversation and insert its one just accepted question
        unless a row conflicts (the conversation's pending question or the same
        identifier); return whether the question was inserted.

        Call it right after `Conversation.accept`, before any entity query
        whose autoflush would insert the question without the conflict
        clause. A question that was not inserted is left out of the
        conversation.
        """
        db_session.add(conversation)
        [question] = [q for q in conversation.questions if q in db_session.new]
        # The flush writes the conversation and its dropped acceptances; the
        # conflict-tolerant insert below writes the question. Taking the new
        # question out of the collection also takes it out of the session.
        conversation.questions.remove(question)
        await db_session.flush()
        inserted = await db_session.scalar(
            insert(agent_questions)
            .values(
                account_id=question.account_id,
                id=question.id,
                conversation_id=question.conversation_id,
                previous_question_id=question.previous_question_id,
                text=question.text,
                status=question.status,
                accepted_at=question.accepted_at,
            )
            .on_conflict_do_nothing()
            .returning(agent_questions.c.id)
        )
        if inserted is None:
            return False
        make_transient_to_detached(question)
        db_session.add(question)
        conversation.questions.append(question)
        # Nothing to write: this marks the collection with it as stored.
        await db_session.flush()
        return True

    async def save(self, db_session: AsyncSession, conversation: Conversation) -> None:
        """Write the conversation's changed and removed questions."""
        db_session.add(conversation)
        await db_session.flush()

    async def delete(
        self, db_session: AsyncSession, conversation: Conversation
    ) -> None:
        """Delete the conversation row and its questions; answer records stay."""
        await db_session.delete(conversation)
        await db_session.flush()


class ConversationListQuery:
    async def list_asked(
        self, db_session: AsyncSession, account_id: UUID
    ) -> list[ConversationSummary]:
        """The account's conversations with an answer, last asked first."""
        result = await db_session.execute(
            select(
                agent_conversations.c.id,
                agent_conversations.c.title,
                agent_conversations.c.created_at,
                agent_conversations.c.last_asked_at,
            )
            .where(
                agent_conversations.c.account_id == account_id,
                agent_conversations.c.last_asked_at.is_not(None),
            )
            .order_by(
                agent_conversations.c.last_asked_at.desc(),
                agent_conversations.c.id.desc(),
            )
        )
        return [
            ConversationSummary(
                id=row.id,
                title=row.title,
                created_at=row.created_at,
                last_asked_at=row.last_asked_at,
            )
            for row in result
        ]


class QuestionStopQuery:
    """Reads one acceptance's question row by its primary key: whether a stop
    was requested for it and whether its answer is still being made."""

    async def stop_requested(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        question_id: UUID,
        accepted_at: datetime,
    ) -> bool:
        """Whether the pending question accepted at `accepted_at` has a stop
        request."""
        return bool(
            await db_session.scalar(
                select(
                    exists().where(
                        agent_questions.c.account_id == account_id,
                        agent_questions.c.id == question_id,
                        agent_questions.c.status == QuestionStatus.PENDING,
                        agent_questions.c.accepted_at == accepted_at,
                        agent_questions.c.stop_requested_at.is_not(None),
                    )
                )
            )
        )

    async def is_making(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        question_id: UUID,
        accepted_at: datetime,
    ) -> bool:
        """Whether the question accepted at `accepted_at` is still pending."""
        return bool(
            await db_session.scalar(
                select(
                    exists().where(
                        agent_questions.c.account_id == account_id,
                        agent_questions.c.id == question_id,
                        agent_questions.c.status == QuestionStatus.PENDING,
                        agent_questions.c.accepted_at == accepted_at,
                    )
                )
            )
        )

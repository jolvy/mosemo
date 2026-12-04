"""The acceptance when the pending insert loses a race (#429)."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.application.questions import QuestionAttempts
from mosemo.agent.application.usage import AlwaysAllowUsagePolicy
from mosemo.agent.domain.answers import QuestionSettings
from mosemo.agent.domain.conversations import (
    Conversation,
    ConversationBusyError,
    NewQuestion,
)
from mosemo.agent.infrastructure.answer_records import AnswerRecordRepository
from mosemo.agent.infrastructure.conversations import ConversationRepository
from mosemo.identity.public import AccountDirectory


class ActiveAccounts(AccountDirectory):
    """Every account is active."""

    def __init__(self) -> None:
        pass

    async def ensure_active(self, db_session: AsyncSession, account_id: UUID) -> None:
        return None


class RacedConversations(ConversationRepository):
    """Another request inserted the same pending question first."""

    async def find_locked_by_question(
        self, db_session: AsyncSession, *, account_id: UUID, question_id: UUID
    ) -> Conversation | None:
        return None

    async def add_pending(
        self, db_session: AsyncSession, conversation: Conversation
    ) -> bool:
        return False


@pytest.mark.asyncio
async def test_a_pending_question_not_inserted_is_a_busy_conversation() -> None:
    attempts = QuestionAttempts(
        accounts=ActiveAccounts(),
        conversations=RacedConversations(),
        records=AnswerRecordRepository(),
        usage=AlwaysAllowUsagePolicy(),
        settings=QuestionSettings(),
    )
    question = NewQuestion(
        account_id=uuid4(), id=uuid4(), conversation_id=None, text="집중은?"
    )
    with pytest.raises(ConversationBusyError):
        await attempts.accept(
            AsyncSession(), question, now=datetime(2026, 11, 10, tzinfo=UTC)
        )

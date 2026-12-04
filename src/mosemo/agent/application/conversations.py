"""대화 목록·조회·삭제: an account reads and deletes only its own conversations
that have an answered question; any other is a `ConversationNotFoundError`.

A deleted account raises identity's `AccountNotFoundError`. Nothing here logs
question, answer or title text.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.domain.answers import ConversationNotFoundError, QuestionSettings
from mosemo.agent.domain.conversations import Conversation, ConversationSummary
from mosemo.agent.infrastructure.conversations import (
    ConversationListQuery,
    ConversationRepository,
)
from mosemo.identity.public import AccountDirectory
from mosemo.platform.database.transactions import read_snapshot, unit_of_work
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.application.use_case import UseCase


class ListConversations(UseCase):
    def __init__(
        self, *, accounts: AccountDirectory, conversations: ConversationListQuery
    ) -> None:
        self._accounts = accounts
        self._conversations = conversations

    async def execute(
        self, db_session: AsyncSession, account_id: UUID
    ) -> list[ConversationSummary]:
        """Every listed conversation, last asked first."""
        async with read_snapshot(db_session):
            await self._accounts.ensure_active(db_session, account_id)
            return await self._conversations.list_asked(db_session, account_id)


class GetConversation(UseCase):
    def __init__(
        self, *, accounts: AccountDirectory, conversations: ConversationRepository
    ) -> None:
        self._accounts = accounts
        self._conversations = conversations

    async def execute(
        self, db_session: AsyncSession, *, account_id: UUID, conversation_id: UUID
    ) -> Conversation:
        """The conversation with its stored answers, as they were made."""
        async with read_snapshot(db_session):
            await self._accounts.ensure_active(db_session, account_id)
            conversation = await self._conversations.find(
                db_session, account_id=account_id, conversation_id=conversation_id
            )
        if conversation is None or not conversation.is_shown():
            raise ConversationNotFoundError
        return conversation


class DeleteConversation(UseCase):
    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        conversations: ConversationRepository,
        settings: QuestionSettings,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._conversations = conversations
        self._settings = settings
        self._dispatcher = dispatcher
        self._clock = clock

    async def execute(
        self, db_session: AsyncSession, *, account_id: UUID, conversation_id: UUID
    ) -> None:
        """Delete the conversation and its questions; answer records stay.

        Raises the conversation's `ConversationBusyError` while an answer is
        being made.
        """
        async with unit_of_work(db_session, self._dispatcher):
            await self._accounts.ensure_active(db_session, account_id)
            conversation = await self._conversations.find_locked(
                db_session, account_id=account_id, conversation_id=conversation_id
            )
            if conversation is None or not conversation.is_shown():
                raise ConversationNotFoundError
            conversation.check_deletable(
                now=self._clock(), expiry=self._settings.acceptance_expiry
            )
            await self._conversations.delete(db_session, conversation)

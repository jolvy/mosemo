"""Agent assembly for the assembly roots: mapping, the purger, settings, the
question use case and the router."""

from dataclasses import dataclass
from datetime import timedelta

from fastapi import APIRouter

from mosemo.agent.application.activity_lookup import ActivityLookups
from mosemo.agent.application.conversations import (
    DeleteConversation,
    GetConversation,
    ListConversations,
)
from mosemo.agent.application.ports import AnswerModel
from mosemo.agent.application.purge import AgentPurger
from mosemo.agent.application.questions import (
    AnswerRequests,
    AnswerWriter,
    AskQuestion,
    QuestionAttempts,
)
from mosemo.agent.application.usage import AlwaysAllowUsagePolicy, UsagePolicy
from mosemo.agent.domain.activity_queries import DEFAULT_QUERY_LIMIT
from mosemo.agent.domain.answers import DEFAULT_ANSWER_TIMEOUT, QuestionSettings
from mosemo.agent.infrastructure.answer_model import (
    DEFAULT_MODEL_REQUEST_LIMIT,
    TEST_MODEL,
    ModelEffort,
    PydanticAIAnswerModel,
)
from mosemo.agent.infrastructure.answer_records import AnswerRecordRepository
from mosemo.agent.infrastructure.conversations import (
    ConversationListQuery,
    ConversationRepository,
)
from mosemo.agent.infrastructure.purges import AgentRowDeleter
from mosemo.agent.infrastructure.tables import map_tables
from mosemo.agent.presentation.error_docs import ERROR_DOCS
from mosemo.agent.presentation.router import create_router
from mosemo.analytics.public import PeriodLapseReader, PeriodStatsReader
from mosemo.identity.public import AccountDirectory
from mosemo.labels.public import LabelCatalog
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher

__all__ = [
    "DEFAULT_MODEL_REQUEST_LIMIT",
    "ERROR_DOCS",
    "TEST_MODEL",
    "AgentConfig",
    "AgentQuestions",
    "AlwaysAllowUsagePolicy",
    "ModelEffort",
    "PydanticAIAnswerModel",
    "QuestionSettings",
    "create_agent_purger",
    "map_tables",
]


def create_agent_purger() -> AgentPurger:
    return AgentPurger(rows=AgentRowDeleter())


@dataclass(frozen=True, kw_only=True)
class AgentConfig:
    """Agent values the assembly root reads from its settings.

    `model` is a `provider:model` string, or PydanticAI's `test` that the
    assembly root refuses in production. `model_effort` is how much an
    Anthropic model thinks; other providers ignore it.
    """

    model: str
    model_effort: ModelEffort | None = None
    questions_enabled: bool = True
    answer_timeout_seconds: float = DEFAULT_ANSWER_TIMEOUT.total_seconds()
    model_request_limit: int = DEFAULT_MODEL_REQUEST_LIMIT
    query_limit: int = DEFAULT_QUERY_LIMIT

    def question_settings(self) -> QuestionSettings:
        return QuestionSettings(
            questions_enabled=self.questions_enabled,
            answer_timeout=timedelta(seconds=self.answer_timeout_seconds),
        )

    def answer_model(self) -> PydanticAIAnswerModel:
        """Raises `ValueError` for a model without a provider prefix."""
        return PydanticAIAnswerModel(
            self.model,
            request_limit=self.model_request_limit,
            effort=self.model_effort,
        )


class AgentQuestions:
    """The question collaborators built once when an assembly root starts.

    The answer model and the usage policy are arguments of `ask_question` and
    `router` so that the assembly root, or a test, picks them.
    """

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        labels: LabelCatalog,
        lapses: PeriodLapseReader,
        stats: PeriodStatsReader,
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._labels = labels
        self._lapses = lapses
        self._stats = stats
        self._clock = clock

    def ask_question(
        self,
        *,
        model: AnswerModel,
        usage: UsagePolicy,
        settings: QuestionSettings,
        dispatcher: EventDispatcher,
        query_limit: int = DEFAULT_QUERY_LIMIT,
    ) -> AskQuestion:
        conversations = ConversationRepository()
        return AskQuestion(
            attempts=QuestionAttempts(
                accounts=self._accounts,
                conversations=conversations,
                records=AnswerRecordRepository(),
                usage=usage,
                settings=settings,
            ),
            requests=AnswerRequests(
                conversations=conversations,
                accounts=self._accounts,
                labels=self._labels,
                clock=self._clock,
            ),
            writer=AnswerWriter(
                lookups=ActivityLookups(
                    accounts=self._accounts,
                    lapses=self._lapses,
                    stats=self._stats,
                    clock=self._clock,
                    query_limit=query_limit,
                ),
                model=model,
                settings=settings,
            ),
            dispatcher=dispatcher,
            clock=self._clock,
        )

    def router(
        self,
        *,
        model: AnswerModel,
        usage: UsagePolicy,
        settings: QuestionSettings,
        dispatcher: EventDispatcher,
        query_limit: int = DEFAULT_QUERY_LIMIT,
    ) -> APIRouter:
        """The question and conversation routes."""
        conversations = ConversationRepository()
        return create_router(
            ask_question=self.ask_question(
                model=model,
                usage=usage,
                settings=settings,
                dispatcher=dispatcher,
                query_limit=query_limit,
            ),
            list_conversations=ListConversations(
                accounts=self._accounts, conversations=ConversationListQuery()
            ),
            get_conversation=GetConversation(
                accounts=self._accounts, conversations=conversations
            ),
            delete_conversation=DeleteConversation(
                accounts=self._accounts,
                conversations=conversations,
                settings=settings,
                dispatcher=dispatcher,
                clock=self._clock,
            ),
        )

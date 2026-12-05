"""Agent assembly for the assembly roots: mapping, the purger, settings, the
question use case and the router."""

from dataclasses import dataclass
from datetime import timedelta

from fastapi import APIRouter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mosemo.agent.application.activity_lookup import ActivityLookups
from mosemo.agent.application.conversations import (
    DeleteConversation,
    GetConversation,
    ListConversations,
)
from mosemo.agent.application.ports import AnswerModel
from mosemo.agent.application.purge import AgentPurger
from mosemo.agent.application.questions import (
    AnswerJob,
    AnswerRequests,
    AnswerTasks,
    AnswerWriter,
    AskQuestion,
    CheckStop,
    FinishAnswer,
    MakeAnswer,
    QuestionAttempts,
    StopAnswer,
    StopProgress,
    StreamQuestion,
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
    QuestionStopQuery,
)
from mosemo.agent.infrastructure.purges import AgentRowDeleter
from mosemo.agent.infrastructure.tables import map_tables
from mosemo.agent.presentation.error_docs import ERROR_DOCS
from mosemo.agent.presentation.router import (
    create_conversation_router,
    create_question_router,
)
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
    "create_activity_lookups",
    "create_agent_purger",
    "map_tables",
]


def create_agent_purger() -> AgentPurger:
    return AgentPurger(rows=AgentRowDeleter())


def create_activity_lookups(
    *,
    accounts: AccountDirectory,
    lapses: PeriodLapseReader,
    stats: PeriodStatsReader,
    clock: Clock,
) -> ActivityLookups:
    """The activity queries the answer model calls, over analytics' period
    aggregates."""
    return ActivityLookups(accounts=accounts, lapses=lapses, stats=stats, clock=clock)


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
            query_limit=self.query_limit,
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

    The answer model and the usage policy are arguments of `ask_question`,
    `stream_question`, `stop_answer` and `router` so that the assembly root, or a test,
    picks them. `sessions` opens the answer jobs' own sessions; the answer
    jobs the question use cases built here start are kept to be waited for or
    cancelled.
    """

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        labels: LabelCatalog,
        lookups: ActivityLookups,
        sessions: async_sessionmaker[AsyncSession],
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._labels = labels
        self._lookups = lookups
        self._sessions = sessions
        self._clock = clock
        self._tasks = AnswerTasks()

    async def wait_for_answers(self) -> None:
        """Returns once no answer job is running."""
        await self._tasks.wait_all()

    async def cancel_answers(self) -> None:
        """Cancels the running answer jobs and waits for them to end; their
        acceptances expire."""
        await self._tasks.cancel_all()

    def ask_question(
        self,
        *,
        model: AnswerModel,
        usage: UsagePolicy,
        settings: QuestionSettings,
        dispatcher: EventDispatcher,
    ) -> AskQuestion:
        attempts, job = self._answering(
            model=model, usage=usage, settings=settings, dispatcher=dispatcher
        )
        return AskQuestion(
            attempts=attempts,
            job=job,
            tasks=self._tasks,
            dispatcher=dispatcher,
            clock=self._clock,
        )

    def stream_question(
        self,
        *,
        model: AnswerModel,
        usage: UsagePolicy,
        settings: QuestionSettings,
        dispatcher: EventDispatcher,
    ) -> StreamQuestion:
        attempts, job = self._answering(
            model=model, usage=usage, settings=settings, dispatcher=dispatcher
        )
        return StreamQuestion(
            attempts=attempts,
            job=job,
            tasks=self._tasks,
            dispatcher=dispatcher,
            clock=self._clock,
        )

    def stop_answer(
        self,
        *,
        usage: UsagePolicy,
        settings: QuestionSettings,
        dispatcher: EventDispatcher,
    ) -> StopAnswer:
        """The stop request; `usage` is only the attempts' collaborator, the
        stop never asks it."""
        conversations = ConversationRepository()
        return StopAnswer(
            attempts=self._attempts(
                conversations=conversations, usage=usage, settings=settings
            ),
            progress=StopProgress(
                stops=QuestionStopQuery(), conversations=conversations
            ),
            settings=settings,
            dispatcher=dispatcher,
            clock=self._clock,
        )

    def _attempts(
        self,
        *,
        conversations: ConversationRepository,
        usage: UsagePolicy,
        settings: QuestionSettings,
    ) -> QuestionAttempts:
        return QuestionAttempts(
            accounts=self._accounts,
            conversations=conversations,
            records=AnswerRecordRepository(),
            usage=usage,
            settings=settings,
        )

    def _answering(
        self,
        *,
        model: AnswerModel,
        usage: UsagePolicy,
        settings: QuestionSettings,
        dispatcher: EventDispatcher,
    ) -> tuple[QuestionAttempts, AnswerJob]:
        """The acceptance and the answer job the question use cases share."""
        conversations = ConversationRepository()
        attempts = self._attempts(
            conversations=conversations, usage=usage, settings=settings
        )
        make = MakeAnswer(
            requests=AnswerRequests(
                conversations=conversations,
                accounts=self._accounts,
                labels=self._labels,
                clock=self._clock,
            ),
            writer=AnswerWriter(
                lookups=self._lookups,
                model=model,
                settings=settings,
            ),
        )
        return attempts, AnswerJob(
            sessions=self._sessions,
            make=make,
            check_stop=CheckStop(stops=QuestionStopQuery()),
            finish=FinishAnswer(
                attempts=attempts, dispatcher=dispatcher, clock=self._clock
            ),
            settings=settings,
        )

    def router(
        self,
        *,
        model: AnswerModel,
        usage: UsagePolicy,
        settings: QuestionSettings,
        dispatcher: EventDispatcher,
    ) -> APIRouter:
        """The question, answer stop and conversation routes."""
        conversations = ConversationRepository()
        router = APIRouter()
        router.include_router(
            create_question_router(
                ask_question=self.ask_question(
                    model=model,
                    usage=usage,
                    settings=settings,
                    dispatcher=dispatcher,
                ),
                stream_question=self.stream_question(
                    model=model,
                    usage=usage,
                    settings=settings,
                    dispatcher=dispatcher,
                ),
                stop_answer=self.stop_answer(
                    usage=usage, settings=settings, dispatcher=dispatcher
                ),
            )
        )
        router.include_router(
            create_conversation_router(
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
        )
        return router

"""Agent assembly for the assembly roots: mapping, the purger and the
question use case."""

from mosemo.agent.application.activity_lookup import ActivityLookups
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
from mosemo.agent.domain.answers import QuestionSettings
from mosemo.agent.infrastructure.answer_model import (
    DEFAULT_MODEL_REQUEST_LIMIT,
    PydanticAIAnswerModel,
)
from mosemo.agent.infrastructure.answer_records import AnswerRecordRepository
from mosemo.agent.infrastructure.conversations import ConversationRepository
from mosemo.agent.infrastructure.purges import AgentRowDeleter
from mosemo.agent.infrastructure.tables import map_tables
from mosemo.analytics.public import PeriodLapseReader, PeriodStatsReader
from mosemo.identity.public import AccountDirectory
from mosemo.labels.public import LabelCatalog
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher

__all__ = [
    "DEFAULT_MODEL_REQUEST_LIMIT",
    "AgentQuestions",
    "AlwaysAllowUsagePolicy",
    "PydanticAIAnswerModel",
    "QuestionSettings",
    "create_agent_purger",
    "map_tables",
]


def create_agent_purger() -> AgentPurger:
    return AgentPurger(rows=AgentRowDeleter())


class AgentQuestions:
    """The question collaborators built once when an assembly root starts.

    The answer model and the usage policy are arguments of `ask_question` so
    that the assembly root, or a test, picks them.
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

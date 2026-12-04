"""What the answer model receives and returns, how its failures read, and the
errors of asking a question.

The model's implementation imports these types only, never agent application.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from uuid import UUID

from mosemo.agent.domain.activity_queries import (
    LapseContextArguments,
    LapsePatternArguments,
    TargetTransitionsArguments,
    UsageArguments,
)
from mosemo.agent.domain.answer_records import AnswerOutcome
from mosemo.agent.domain.evidence import (
    Evidence,
    LapseContextEvidence,
    LapsePatternEvidence,
    TargetTransitionsEvidence,
    UsageEvidence,
)

# The four activity queries as the model calls them: arguments → result.
type LapsePatternRunner = Callable[
    [LapsePatternArguments], Awaitable[LapsePatternEvidence]
]
type LapseContextRunner = Callable[
    [LapseContextArguments], Awaitable[LapseContextEvidence]
]
type UsageRunner = Callable[[UsageArguments], Awaitable[UsageEvidence]]
type TargetTransitionsRunner = Callable[
    [TargetTransitionsArguments], Awaitable[TargetTransitionsEvidence]
]


@dataclass(frozen=True, kw_only=True)
class PriorTurn:
    """An answered question of the conversation: its text, answer text and
    answer evidence."""

    question: str
    answer: str
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True, kw_only=True)
class LabelName:
    id: UUID
    display_name: str


@dataclass(frozen=True, kw_only=True)
class AnswerRequest:
    """The prior turns in acceptance order, the values that change between
    questions (today's date and the timezone of the account, its active
    labels) and the new question."""

    prior_turns: tuple[PriorTurn, ...]
    today: date
    timezone: str
    labels: tuple[LabelName, ...]
    question: str


@dataclass(frozen=True, kw_only=True)
class AnswerDraft:
    """The model's answer text and what making it took."""

    text: str
    model: str
    prompt_version: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int


class AnswerModelFailure(StrEnum):
    MODEL_ERROR = "model_error"
    REQUEST_LIMIT = "request_limit"


class AnswerModelError(Exception):
    """The answer model could not make an answer."""

    def __init__(self, failure: AnswerModelFailure) -> None:
        super().__init__(f"the answer model failed: {failure.value}")
        self.failure = failure


@dataclass(frozen=True, kw_only=True)
class AnswerAttempt:
    """How making one answer went: the model's draft or the failure outcome,
    and the activity queries it ran (their evidence in order and how many
    were called)."""

    result: AnswerDraft | AnswerOutcome
    evidence: tuple[Evidence, ...]
    query_count: int


DEFAULT_ANSWER_TIMEOUT = timedelta(seconds=45)


@dataclass(frozen=True, kw_only=True)
class QuestionSettings:
    """Whether questions are taken, and how long making an answer may take."""

    questions_enabled: bool = True
    answer_timeout: timedelta = DEFAULT_ANSWER_TIMEOUT

    @property
    def acceptance_expiry(self) -> timedelta:
        """An acceptance runs out after twice the answer time limit."""
        return self.answer_timeout * 2


@dataclass(frozen=True, kw_only=True)
class AnswerUsage:
    """What one successful answer used, handed to the usage policy."""

    account_id: UUID
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int


class ConversationNotFoundError(Exception):
    """The account has no such conversation."""


class UsageDeniedError(Exception):
    """The usage policy refused the question."""


class AnswerUnavailableError(Exception):
    """No answer was made; the question is not kept in the conversation."""

    def __init__(self, outcome: AnswerOutcome | None = None) -> None:
        super().__init__("no answer was made")
        # None when questions are switched off and nothing was tried.
        self.outcome = outcome

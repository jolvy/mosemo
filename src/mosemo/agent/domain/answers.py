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
    DEFAULT_QUERY_LIMIT,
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
class ActivityQueryRunners:
    """The four activity queries of one question, as the model calls them."""

    lapse_pattern: LapsePatternRunner
    lapse_context: LapseContextRunner
    usage: UsageRunner
    target_transitions: TargetTransitionsRunner


@dataclass(frozen=True, kw_only=True)
class TextPiece:
    """The next piece of text the model wrote, following the pieces since the
    last rollback."""

    text: str


@dataclass(frozen=True)
class TextRollback:
    """The pieces since the last rollback came before a query call: they are
    not the answer."""


# What the model tells as it writes: a text piece or a rollback.
type AnswerTextListener = Callable[[TextPiece | TextRollback], None]


@dataclass(frozen=True, kw_only=True)
class EvidenceFound:
    """An activity query ended with this answer evidence."""

    evidence: Evidence


# What an answer job tells as it makes the answer, in order.
type AnswerNote = EvidenceFound | TextPiece | TextRollback
type AnswerListener = Callable[[AnswerNote], None]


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
    """The model's answer text and what making it took. A `stopped` draft is
    the text the model had written when it was told to stop."""

    text: str
    stopped: bool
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
    were called), and whether the answer job saw a stop mark for its
    acceptance while making it; once the stop request drops the acceptance
    the mark cannot be read again."""

    result: AnswerDraft | AnswerOutcome
    evidence: tuple[Evidence, ...]
    query_count: int
    stop_seen: bool = False


DEFAULT_ANSWER_TIMEOUT = timedelta(seconds=45)


@dataclass(frozen=True, kw_only=True)
class QuestionSettings:
    """Whether questions are taken, how long making an answer may take, how
    many activity queries it may call, and the pacing of an answer stop.

    The stop values are not settings of the assembly root; tests shorten them.
    """

    questions_enabled: bool = True
    answer_timeout: timedelta = DEFAULT_ANSWER_TIMEOUT
    query_limit: int = DEFAULT_QUERY_LIMIT
    # How often an answer job reads whether a stop was requested.
    stop_check_interval: timedelta = timedelta(seconds=0.5)
    # How long a stop request waits for the answer job to finish.
    stop_wait: timedelta = timedelta(seconds=5)
    # How often a stop request reads whether the answer job finished.
    stop_poll_interval: timedelta = timedelta(seconds=0.25)

    @property
    def acceptance_expiry(self) -> timedelta:
        """An acceptance runs out after twice the answer time limit."""
        return self.answer_timeout * 2


@dataclass(frozen=True, kw_only=True)
class AnswerUsage:
    """What making one answer used, handed to the usage policy: a saved
    answer, or a question the account stopped, also one stopped before any
    text and so not saved."""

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
        # None when questions are switched off and nothing was tried, or
        # when the answer job broke off before its finish.
        self.outcome = outcome

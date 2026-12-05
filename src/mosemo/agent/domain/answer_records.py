from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid7

from mosemo.shared.domain.aggregates import AggregateRoot


class AnswerOutcome(StrEnum):
    """How one question's answer making ended."""

    ANSWERED = "answered"
    MODEL_ERROR = "model_error"
    TIMEOUT = "timeout"
    TOOL_LIMIT = "tool_limit"
    QUERY_ERROR = "query_error"
    EXPIRED = "expired"
    STOPPED = "stopped"


@dataclass(eq=False, repr=False, kw_only=True)
class AnswerRecord(AggregateRoot):
    """The measurement of one answer attempt.

    It has no conversation or question identifier and no question, answer or
    title text. The model, prompt version and token counts are None when no
    answer was made.
    """

    account_id: UUID
    created_at: datetime
    outcome: AnswerOutcome
    duration_ms: int
    tool_calls: int
    model: str | None = None
    prompt_version: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    id: UUID = field(default_factory=uuid7)

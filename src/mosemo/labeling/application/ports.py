from collections.abc import Sequence
from typing import Protocol

from mosemo.labeling.domain.suggestions import SuggestionInput, SuggestionResult


class ActivityEmbedder(Protocol):
    """The activity context embedder; implemented by `GeminiActivityEmbedder`.

    Returns one vector per activity context, in the same order. Any failure,
    including a partial answer, raises `ActivityEmbeddingError`.

    Called outside any transaction.
    """

    async def embed(self, activities: Sequence[str]) -> list[list[float]]: ...


class LabelSuggester(Protocol):
    """The AI label suggester; implemented by `JevLabelSuggester` and
    `GeminiLabelSuggester`, one picked by the batch jobs' `LABEL_PROVIDER`.

    The result holds the chosen answer and that answer's probability.

    Called outside any transaction. Any exception counts as a failed attempt,
    except `SuggestionRateLimitedError` (HTTP 429), which gives the attempt back
    and stops the sweep run.
    """

    async def suggest(self, request: SuggestionInput) -> SuggestionResult: ...


class ModelCallLimiter(Protocol):
    """The per-model call limits that every batch process shares; implemented
    by `RedisModelCallLimiter`.

    Called outside any transaction, around one model call: `reserve` before it
    and `record` after an answer that tells its input tokens.
    """

    async def reserve(self) -> str:
        """Hold room for one call and return the reservation.

        Waits while the limits are full. Raises `SuggestionRateLimitedError`
        when the wait would pass its bound or the limit store cannot be used;
        the model is not called then.
        """
        ...

    async def record(self, reservation: str, *, input_tokens: int) -> None:
        """Count the call's actual input tokens instead of the reserved ones.

        A store failure is logged, not raised; the reserved count stays.
        """
        ...

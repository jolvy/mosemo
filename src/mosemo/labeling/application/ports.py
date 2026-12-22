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

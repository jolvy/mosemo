import asyncio
from typing import Protocol

from mosemo.agent.domain.answers import (
    ActivityQueryRunners,
    AnswerDraft,
    AnswerRequest,
    AnswerTextListener,
)


class AnswerModel(Protocol):
    """The external model that writes an answer, calling the activity queries
    it needs one at a time.

    Called outside any transaction. Tells `on_text` each text piece as the
    model writes it, and a rollback once the pieces turn out to come before a
    query call. When `stop` is set it stops the model and returns a `stopped`
    draft; set before the call, the model is not called. Raises
    `AnswerModelError` with its failure kind; an error a query raised may come
    out as it is.
    """

    async def answer(
        self,
        request: AnswerRequest,
        *,
        queries: ActivityQueryRunners,
        on_text: AnswerTextListener,
        stop: asyncio.Event,
    ) -> AnswerDraft: ...

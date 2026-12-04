from typing import Protocol

from mosemo.agent.domain.answers import (
    AnswerDraft,
    AnswerRequest,
    LapseContextRunner,
    LapsePatternRunner,
    TargetTransitionsRunner,
    UsageRunner,
)


class AnswerModel(Protocol):
    """The external model that writes an answer, calling the activity queries
    it needs one at a time.

    Called outside any transaction. Raises `AnswerModelError` with its failure
    kind; an error a query raised may come out as it is.
    """

    async def answer(
        self,
        request: AnswerRequest,
        *,
        lapse_pattern: LapsePatternRunner,
        lapse_context: LapseContextRunner,
        usage: UsageRunner,
        target_transitions: TargetTransitionsRunner,
    ) -> AnswerDraft: ...

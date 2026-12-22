"""`SuggestionCall`: the suggester within the model call limits (#536)."""

import asyncio
from uuid import uuid4

import pytest

from mosemo.labeling.application.proposals import SuggestionCall
from mosemo.labeling.domain.suggestions import (
    LabelCandidate,
    SuggestionInput,
    SuggestionRateLimitedError,
    SuggestionResult,
)

REQUEST = SuggestionInput(
    activity="app_name: Editor", labels=(LabelCandidate(uuid4(), "Work"),)
)


class Suggester:
    def __init__(self, input_tokens: int | None) -> None:
        self.input_tokens = input_tokens
        self.calls = 0

    async def suggest(self, request: SuggestionInput) -> SuggestionResult:
        self.calls += 1
        return SuggestionResult(
            label_id=None,
            provider="test",
            model="fixed",
            prompt_version="v3",
            input_tokens=self.input_tokens,
            output_tokens=1,
            confidence=0.5,
        )


class Limiter:
    def __init__(self, *, wait: float = 0, refuse: bool = False) -> None:
        self.wait = wait
        self.refuse = refuse
        self.records: list[tuple[str, int]] = []

    async def reserve(self) -> str:
        if self.refuse:
            raise SuggestionRateLimitedError("Model call limit wait exceeded")
        await asyncio.sleep(self.wait)
        return "reservation:1000"

    async def record(self, reservation: str, *, input_tokens: int) -> None:
        self.records.append((reservation, input_tokens))


@pytest.mark.asyncio
async def test_without_a_limiter_the_suggester_is_asked_at_once() -> None:
    suggester = Suggester(input_tokens=600)

    answer = await SuggestionCall(suggester=suggester, limiter=None).ask(REQUEST)

    assert answer.request is REQUEST
    assert answer.result.input_tokens == 600
    assert suggester.calls == 1


@pytest.mark.asyncio
async def test_the_actual_input_tokens_are_recorded_and_the_wait_is_not_latency() -> (
    None
):
    limiter = Limiter(wait=0.3)

    answer = await SuggestionCall(
        suggester=Suggester(input_tokens=600), limiter=limiter
    ).ask(REQUEST)

    assert limiter.records == [("reservation:1000", 600)]
    assert answer.latency_ms < 200


@pytest.mark.asyncio
async def test_an_answer_without_input_tokens_keeps_the_reservation() -> None:
    limiter = Limiter()

    await SuggestionCall(suggester=Suggester(input_tokens=None), limiter=limiter).ask(
        REQUEST
    )

    assert limiter.records == []


@pytest.mark.asyncio
async def test_a_refused_reservation_does_not_call_the_suggester() -> None:
    suggester = Suggester(input_tokens=600)

    with pytest.raises(SuggestionRateLimitedError):
        await SuggestionCall(suggester=suggester, limiter=Limiter(refuse=True)).ask(
            REQUEST
        )

    assert suggester.calls == 0

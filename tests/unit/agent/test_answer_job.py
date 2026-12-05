"""The answer job's stop check beside the answer making, with the making,
the check and the finish replaced."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mosemo.agent.application.questions import (
    AnswerEnd,
    AnswerJob,
    CheckStop,
    FinishAnswer,
    MakeAnswer,
    ignore_notes,
)
from mosemo.agent.domain.answer_records import AnswerOutcome
from mosemo.agent.domain.answers import (
    AnswerAttempt,
    AnswerListener,
    QuestionSettings,
)
from mosemo.agent.domain.conversations import Question
from tests.support.agent import fake_draft

pytestmark = pytest.mark.asyncio

PENDING = Question(
    account_id=uuid4(),
    id=uuid4(),
    conversation_id=uuid4(),
    previous_question_id=None,
    text="집중은?",
    accepted_at=datetime(2026, 11, 10, tzinfo=UTC),
)


class StoppableMake(MakeAnswer):
    """Waits for the stop and answers a stopped draft."""

    def __init__(self) -> None:
        self.cancelled = False

    async def execute(
        self,
        db_session: AsyncSession,
        pending: Question,
        *,
        listener: AnswerListener,
        stop: asyncio.Event,
    ) -> AnswerAttempt:
        try:
            await asyncio.wait_for(stop.wait(), timeout=20)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return AnswerAttempt(
            result=fake_draft("멈춘 답변", stopped=True), evidence=(), query_count=0
        )


class ScriptedCheck(CheckStop):
    """No stop for the first `misses` checks, then a stop, or `error`."""

    def __init__(self, *, misses: int, error: Exception | None = None) -> None:
        self.misses = misses
        self.error = error
        self.checks = 0

    async def execute(self, db_session: AsyncSession, pending: Question) -> bool:
        self.checks += 1
        if self.checks <= self.misses:
            return False
        if self.error is not None:
            raise self.error
        return True


class KeptFinish(FinishAnswer):
    def __init__(self) -> None:
        self.attempts: list[AnswerAttempt] = []

    async def execute(
        self,
        db_session: AsyncSession,
        *,
        pending: Question,
        attempt: AnswerAttempt,
        duration_ms: int,
    ) -> AnswerEnd:
        self.attempts.append(attempt)
        return AnswerEnd(outcome=AnswerOutcome.STOPPED)


SETTINGS = QuestionSettings(stop_check_interval=timedelta(milliseconds=10))


def job(make: MakeAnswer, check: CheckStop, finish: FinishAnswer) -> AnswerJob:
    # Sessions without a bind: the replaced parts never use them.
    return AnswerJob(
        sessions=async_sessionmaker(),
        make=make,
        check_stop=check,
        finish=finish,
        settings=SETTINGS,
    )


async def test_a_stop_seen_by_the_check_stops_the_making_and_is_finished() -> None:
    finish = KeptFinish()
    check = ScriptedCheck(misses=2)

    end = await job(StoppableMake(), check, finish).run(
        PENDING, started=0, listener=ignore_notes
    )

    assert end.outcome is AnswerOutcome.STOPPED
    assert check.checks == 3
    [attempt] = finish.attempts
    assert attempt.result == fake_draft("멈춘 답변", stopped=True)


async def test_a_failed_check_ends_the_job_without_an_outcome() -> None:
    """The other exceptions' path: the making is cancelled, nothing is
    finished, and the acceptance is left to expire."""
    make, finish = StoppableMake(), KeptFinish()

    end = await job(make, ScriptedCheck(misses=1, error=OSError()), finish).run(
        PENDING, started=0, listener=ignore_notes
    )

    assert end == AnswerEnd()
    assert make.cancelled
    assert finish.attempts == []

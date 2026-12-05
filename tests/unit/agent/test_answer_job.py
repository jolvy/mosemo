"""The answer job's stop check beside the answer making, with the making,
the check and the finish replaced."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mosemo.agent.application import questions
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
    """Answers each check from `script` (a result or an error to raise), then
    a stop."""

    def __init__(self, *script: bool | Exception) -> None:
        self.script = list(script)
        self.checks = 0

    async def execute(self, db_session: AsyncSession, pending: Question) -> bool:
        self.checks += 1
        if not self.script:
            return True
        result = self.script.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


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
    check = ScriptedCheck(False, False)

    end = await job(StoppableMake(), check, finish).run(
        PENDING, started=0, listener=ignore_notes
    )

    assert end.outcome is AnswerOutcome.STOPPED
    assert check.checks == 3
    [attempt] = finish.attempts
    assert attempt.result == fake_draft("멈춘 답변", stopped=True)
    assert attempt.stop_seen


async def test_a_failed_check_is_logged_by_type_and_read_again(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TC-19 case B: the making goes on and a later check sees the stop."""
    make, finish = StoppableMake(), KeptFinish()
    check = ScriptedCheck(OSError("비밀 질문"), False)
    # The module's logger straight to caplog, whatever logging configuration
    # an earlier test left.
    monkeypatch.setattr(questions.logger, "disabled", False)
    monkeypatch.setattr(questions.logger, "propagate", False)
    questions.logger.addHandler(caplog.handler)
    try:
        end = await job(make, check, finish).run(
            PENDING, started=0, listener=ignore_notes
        )
    finally:
        questions.logger.removeHandler(caplog.handler)

    assert end.outcome is AnswerOutcome.STOPPED
    assert check.checks == 3
    assert not make.cancelled
    [attempt] = finish.attempts
    assert attempt.stop_seen
    [warning] = [entry for entry in caplog.records if entry.levelname == "WARNING"]
    assert warning.__dict__["error_code"] == "OSError"
    assert "비밀" not in f"{warning.getMessage()} {warning.__dict__}"


class FinishedMake(MakeAnswer):
    """Answers at once, before any stop."""

    def __init__(self) -> None:
        pass

    async def execute(
        self,
        db_session: AsyncSession,
        pending: Question,
        *,
        listener: AnswerListener,
        stop: asyncio.Event,
    ) -> AnswerAttempt:
        return AnswerAttempt(result=fake_draft("답변"), evidence=(), query_count=0)


async def test_a_making_that_ends_before_any_stop_has_not_seen_one() -> None:
    finish = KeptFinish()

    await job(FinishedMake(), ScriptedCheck(False), finish).run(
        PENDING, started=0, listener=ignore_notes
    )

    [attempt] = finish.attempts
    assert not attempt.stop_seen


async def test_a_check_failing_otherwise_ends_the_job_without_an_outcome() -> None:
    """An error not of the database or its connection is the other
    exceptions' path: nothing is finished and the acceptance expires."""
    make, finish = StoppableMake(), KeptFinish()

    end = await job(make, ScriptedCheck(RuntimeError()), finish).run(
        PENDING, started=0, listener=ignore_notes
    )

    assert end == AnswerEnd()
    assert make.cancelled
    assert finish.attempts == []

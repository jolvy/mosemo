"""The answer model stand-in: text notes, gates and the stop signal."""

import asyncio
from datetime import date
from typing import Any

import pytest

from mosemo.agent.domain.answers import (
    ActivityQueryRunners,
    AnswerDraft,
    AnswerRequest,
    TextPiece,
    TextRollback,
)
from tests.support.agent import AnswerCall, FakeAnswerModel, Gate

pytestmark = pytest.mark.asyncio

REQUEST = AnswerRequest(
    prior_turns=(),
    today=date(2026, 11, 10),
    timezone="Asia/Seoul",
    labels=(),
    question="어제 뭐 했어?",
)


async def unused(arguments: Any) -> Any:
    raise AssertionError("not called")


class Run:
    def __init__(self) -> None:
        self.notes: list[TextPiece | TextRollback] = []
        self.stop = asyncio.Event()

    async def answer(self, model: FakeAnswerModel) -> AnswerDraft:
        return await model.answer(
            REQUEST,
            queries=ActivityQueryRunners(
                lapse_pattern=unused,
                lapse_context=unused,
                usage=unused,
                target_transitions=unused,
            ),
            on_text=self.notes.append,
            stop=self.stop,
        )


async def test_the_script_tells_pieces_and_rollbacks_and_answers_its_text() -> None:
    async def script(call: AnswerCall) -> str:
        call.say("조회 ", "전")
        call.roll_back()
        call.say("답변")
        return "답변"

    run = Run()
    draft = await run.answer(FakeAnswerModel(script))

    assert run.notes == [
        TextPiece(text="조회 "),
        TextPiece(text="전"),
        TextRollback(),
        TextPiece(text="답변"),
    ]
    assert draft.text == "답변"
    assert draft.stopped is False


async def test_a_stop_at_a_gate_returns_the_text_told_since_the_rollback() -> None:
    gate = Gate()

    async def script(call: AnswerCall) -> str:
        call.say("조회 전")
        call.roll_back()
        call.say("오후에 ", "이탈이 ")
        await gate.wait()
        return "도달하지 않음"

    run = Run()
    answering = asyncio.create_task(run.answer(FakeAnswerModel(script)))
    await gate.reached.wait()
    run.stop.set()
    draft = await answering

    assert draft.stopped is True
    assert draft.text == "오후에 이탈이 "


async def test_an_opened_gate_lets_the_script_go_on() -> None:
    gate = Gate()

    async def script(call: AnswerCall) -> str:
        await gate.wait()
        return "답변"

    answering = asyncio.create_task(Run().answer(FakeAnswerModel(script)))
    await gate.reached.wait()
    gate.open()

    assert (await answering).text == "답변"


async def test_a_stop_set_before_the_call_runs_no_script() -> None:
    ran: list[int] = []

    async def script(call: AnswerCall) -> str:
        ran.append(call.index)
        return "답변"

    run = Run()
    run.stop.set()
    model = FakeAnswerModel(script)
    draft = await run.answer(model)

    assert ran == []
    assert draft.stopped is True
    assert draft.text == ""
    assert model.requests == [REQUEST]


async def test_a_script_error_comes_out() -> None:
    error = RuntimeError("broken")

    async def script(call: AnswerCall) -> str:
        raise error

    with pytest.raises(RuntimeError) as raised:
        await Run().answer(FakeAnswerModel(script))
    assert raised.value is error

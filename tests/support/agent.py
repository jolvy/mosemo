"""Agent rows inserted straight into the tables, the answer model stand-in,
and the events of a streamed question read from its lines."""

import asyncio
import json
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4, uuid7

from pydantic_ai import RunContext
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import ModelRequestParameters, StreamedResponse
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from pydantic_ai.settings import ModelSettings
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.domain.answer_records import AnswerOutcome
from mosemo.agent.domain.answers import (
    ActivityQueryRunners,
    AnswerDraft,
    AnswerRequest,
    AnswerTextListener,
    LapseContextRunner,
    LapsePatternRunner,
    TargetTransitionsRunner,
    TextPiece,
    TextRollback,
    UsageRunner,
)
from mosemo.agent.infrastructure.tables import (
    agent_answer_records,
    agent_conversations,
    agent_questions,
)
from tests.support.purge import START


async def add_conversation(session: AsyncSession, account_id: UUID) -> UUID:
    conversation_id = uuid7()
    await session.execute(
        insert(agent_conversations).values(
            id=conversation_id,
            account_id=account_id,
            title="이번 주 집중",
            created_at=START,
            last_asked_at=START,
        )
    )
    return conversation_id


def answered(minutes: int) -> dict[str, object]:
    """The answer columns of a question answered `minutes` after START."""
    return {
        "answer_text": "오후에 이탈이 많았습니다.",
        "stopped": False,
        "insufficient_evidence": False,
        "evidence": [],
        "answered_at": START + timedelta(minutes=minutes),
    }


async def add_questions(
    session: AsyncSession, account_id: UUID, conversation_id: UUID, count: int
) -> list[UUID]:
    """`count` answered questions, each after the one before it, so every
    question but the first has a `previous_question_id`."""
    ids = [uuid4() for _ in range(count)]
    await session.execute(
        insert(agent_questions),
        [
            {
                "account_id": account_id,
                "id": question_id,
                "conversation_id": conversation_id,
                "previous_question_id": ids[index - 1] if index else None,
                "text": "언제 집중이 깨졌어?",
                "status": "answered",
                "accepted_at": START + timedelta(minutes=index),
                **answered(index),
            }
            for index, question_id in enumerate(ids)
        ],
    )
    return ids


async def add_answer_records(
    session: AsyncSession, account_id: UUID, count: int
) -> None:
    await session.execute(
        insert(agent_answer_records),
        [
            {
                "id": uuid7(),
                "account_id": account_id,
                "created_at": START,
                "outcome": AnswerOutcome.ANSWERED,
                "model": "openai:fake-model",
                "prompt_version": "v1",
                "input_tokens": 100,
                "output_tokens": 20,
                "cache_read_tokens": 0,
                "duration_ms": 1200,
                "tool_calls": 1,
            }
            for _ in range(count)
        ],
    )


# -- the answer model stand-in -------------------------------------------------


class Gate:
    """A point a fake answer waits at until the test opens it: `reached` is
    set when the answer gets there."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self._opened = asyncio.Event()

    async def wait(self) -> None:
        self.reached.set()
        await asyncio.wait_for(self._opened.wait(), timeout=20)

    def open(self) -> None:
        self._opened.set()


@dataclass(kw_only=True)
class AnswerCall:
    """One call of the fake model: its 0-based index, the request, the
    activity query runners and the text listener it was given, and the text
    it told since the last rollback."""

    index: int
    request: AnswerRequest
    lapse_pattern: LapsePatternRunner
    lapse_context: LapseContextRunner
    usage: UsageRunner
    target_transitions: TargetTransitionsRunner
    on_text: AnswerTextListener
    told: str = field(default="")

    def say(self, *pieces: str) -> None:
        """Tells each piece as the model writing it."""
        for piece in pieces:
            self.on_text(TextPiece(text=piece))
            self.told += piece

    def roll_back(self) -> None:
        """Tells a rollback: the text so far came before a query call."""
        self.on_text(TextRollback())
        self.told = ""


type AnswerScript = Callable[[AnswerCall], Coroutine[Any, Any, str]]

ANSWER_TEXT = "오후에 이탈이 많았습니다."


async def just_answer(call: AnswerCall) -> str:
    return ANSWER_TEXT


def fake_draft(text: str, *, stopped: bool = False) -> AnswerDraft:
    return AnswerDraft(
        text=text,
        stopped=stopped,
        model="openai:fake-model",
        prompt_version="fake-v1",
        input_tokens=120,
        output_tokens=30,
        cache_read_tokens=80,
    )


class FakeAnswerModel:
    """The answer model port's stand-in: runs `script` with the call and
    answers its text; keeps every request it received.

    When the stop signal is set the script is cancelled and the draft is a
    `stopped` one of the text told since the last rollback; set before the
    call, the script does not run and the text is empty."""

    def __init__(self, script: AnswerScript = just_answer) -> None:
        self.script = script
        self.requests: list[AnswerRequest] = []

    async def answer(
        self,
        request: AnswerRequest,
        *,
        queries: ActivityQueryRunners,
        on_text: AnswerTextListener,
        stop: asyncio.Event,
    ) -> AnswerDraft:
        call = AnswerCall(
            index=len(self.requests),
            request=request,
            lapse_pattern=queries.lapse_pattern,
            lapse_context=queries.lapse_context,
            usage=queries.usage,
            target_transitions=queries.target_transitions,
            on_text=on_text,
        )
        self.requests.append(request)
        if stop.is_set():
            return fake_draft("", stopped=True)
        script = asyncio.create_task(self.script(call))
        stopping = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait((script, stopping), return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopping.cancel()
            script.cancel()
            # A cancelled script ends before the caller goes on, as a query
            # cancelled in the caller's own task would.
            await asyncio.wait((script,))
        if script.cancelled():
            return fake_draft(call.told, stopped=True)
        return fake_draft(script.result())


# -- PydanticAI's function model, streamed ------------------------------------

type Respond = Callable[
    [list[ModelMessage], AgentInfo], ModelResponse | Awaitable[ModelResponse]
]


class StreamedFunctionModel(FunctionModel):
    """PydanticAI's function model streaming each response of `respond`: each
    text part as one piece, each tool call whole. A response whose usage has
    values reports that usage instead of the function model's estimate."""

    def __init__(self, respond: Respond, *, model_name: str | None = None) -> None:
        super().__init__(stream_function=self._stream, model_name=model_name)
        self._respond = respond
        self._streamed: StreamedResponse | None = None

    async def _stream(
        self, messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        response = self._respond(messages, info)
        if not isinstance(response, ModelResponse):
            response = await response
        for index, part in enumerate(response.parts):
            if isinstance(part, TextPart):
                yield part.content
            elif isinstance(part, ToolCallPart):
                args = (
                    part.args if isinstance(part.args, str) else json.dumps(part.args)
                )
                yield {index: DeltaToolCall(part.tool_name, args)}
        if response.usage.has_values() and self._streamed is not None:
            # Runs when the stream is drained, before the response is built.
            # PydanticAI 2.48 builds the response usage from this private
            # field; one answer at a time per model object.
            self._streamed._usage = response.usage

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncGenerator[StreamedResponse]:
        async with super().request_stream(
            messages, model_settings, model_request_parameters, run_context
        ) as streamed:
            self._streamed = streamed
            yield streamed


# -- a streamed question's events ----------------------------------------------


@dataclass(frozen=True)
class StreamEvent:
    """One server-sent event: its name and its `data` read as JSON."""

    name: str
    data: Any


def stream_events(lines: Iterable[str]) -> list[StreamEvent]:
    """The events of a `text/event-stream` body read line by line; comment
    lines such as the keep-alive are skipped."""
    events: list[StreamEvent] = []
    name, data = "message", []
    for line in lines:
        if not line:
            if data:
                events.append(StreamEvent(name, json.loads("\n".join(data))))
            name, data = "message", []
        elif line.startswith("event: "):
            name = line.removeprefix("event: ")
        elif line.startswith("data: "):
            data.append(line.removeprefix("data: "))
    if data:
        events.append(StreamEvent(name, json.loads("\n".join(data))))
    return events

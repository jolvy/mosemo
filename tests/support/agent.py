"""Agent rows inserted straight into the tables, and the answer model stand-in."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4, uuid7

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.domain.answer_records import AnswerOutcome
from mosemo.agent.domain.answers import (
    AnswerDraft,
    AnswerRequest,
    LapseContextRunner,
    LapsePatternRunner,
    TargetTransitionsRunner,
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


@dataclass(frozen=True, kw_only=True)
class AnswerCall:
    """One call of the fake model: its 0-based index, the request and the
    activity query runners it was given."""

    index: int
    request: AnswerRequest
    lapse_pattern: LapsePatternRunner
    lapse_context: LapseContextRunner
    usage: UsageRunner
    target_transitions: TargetTransitionsRunner


type AnswerScript = Callable[[AnswerCall], Awaitable[str]]

ANSWER_TEXT = "오후에 이탈이 많았습니다."


async def just_answer(call: AnswerCall) -> str:
    return ANSWER_TEXT


def fake_draft(text: str) -> AnswerDraft:
    return AnswerDraft(
        text=text,
        model="openai:fake-model",
        prompt_version="fake-v1",
        input_tokens=120,
        output_tokens=30,
        cache_read_tokens=80,
    )


class FakeAnswerModel:
    """The answer model port's stand-in: runs `script` with the call and
    answers its text; keeps every request it received."""

    def __init__(self, script: AnswerScript = just_answer) -> None:
        self.script = script
        self.requests: list[AnswerRequest] = []

    async def answer(
        self,
        request: AnswerRequest,
        *,
        lapse_pattern: LapsePatternRunner,
        lapse_context: LapseContextRunner,
        usage: UsageRunner,
        target_transitions: TargetTransitionsRunner,
    ) -> AnswerDraft:
        call = AnswerCall(
            index=len(self.requests),
            request=request,
            lapse_pattern=lapse_pattern,
            lapse_context=lapse_context,
            usage=usage,
            target_transitions=target_transitions,
        )
        self.requests.append(request)
        return fake_draft(await self.script(call))

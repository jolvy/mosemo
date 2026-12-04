"""Insert agent rows straight into the tables (no conversation aggregate yet)."""

from datetime import timedelta
from uuid import UUID, uuid4, uuid7

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.domain.answer_records import AnswerOutcome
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
    """The four answer columns of a question answered `minutes` after START."""
    return {
        "answer_text": "오후에 이탈이 많았습니다.",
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

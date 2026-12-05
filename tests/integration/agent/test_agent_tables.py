"""Constraints of the agent question and answer record tables (#426, #503)."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.infrastructure.tables import agent_answer_records, agent_questions
from tests.support.agent import add_conversation, answered
from tests.support.purge import START, new_account

pytestmark = pytest.mark.asyncio

ANSWER_COLUMN_NAMES = [
    "answer_text",
    "stopped",
    "insufficient_evidence",
    "evidence",
    "answered_at",
]


async def insert_question(
    session: AsyncSession,
    account_id: UUID,
    conversation_id: UUID,
    *,
    status: str,
    **answer: object,
) -> None:
    await session.execute(
        insert(agent_questions).values(
            account_id=account_id,
            id=uuid4(),
            conversation_id=conversation_id,
            text="오늘 뭐 했어?",
            status=status,
            accepted_at=START,
            **answer,
        )
    )


async def conversation(session: AsyncSession) -> tuple[UUID, UUID]:
    account_id = await new_account(session)
    return account_id, await add_conversation(session, account_id)


async def test_answered_and_pending_questions_with_their_columns_are_kept(
    integration_session: AsyncSession,
) -> None:
    account_id, conversation_id = await conversation(integration_session)

    await insert_question(
        integration_session,
        account_id,
        conversation_id,
        status="answered",
        **answered(1),
    )
    await insert_question(
        integration_session, account_id, conversation_id, status="pending"
    )


@pytest.mark.parametrize("missing", ANSWER_COLUMN_NAMES)
async def test_an_answered_question_without_one_answer_column_is_rejected(
    integration_session: AsyncSession, missing: str
) -> None:
    account_id, conversation_id = await conversation(integration_session)
    answer = answered(1)
    del answer[missing]

    with pytest.raises(IntegrityError, match="agent_questions_answer_check"):
        await insert_question(
            integration_session,
            account_id,
            conversation_id,
            status="answered",
            **answer,
        )


@pytest.mark.parametrize("column", ANSWER_COLUMN_NAMES)
async def test_a_pending_question_with_an_answer_column_is_rejected(
    integration_session: AsyncSession, column: str
) -> None:
    account_id, conversation_id = await conversation(integration_session)

    with pytest.raises(IntegrityError, match="agent_questions_answer_check"):
        await insert_question(
            integration_session,
            account_id,
            conversation_id,
            status="pending",
            **{column: answered(1)[column]},
        )


async def test_an_unknown_status_is_rejected(
    integration_session: AsyncSession,
) -> None:
    account_id, conversation_id = await conversation(integration_session)

    with pytest.raises(IntegrityError, match="agent_questions_answer_check"):
        await insert_question(
            integration_session, account_id, conversation_id, status="failed"
        )


async def test_a_second_pending_question_in_a_conversation_is_rejected(
    integration_session: AsyncSession,
) -> None:
    account_id, conversation_id = await conversation(integration_session)
    other_conversation = await add_conversation(integration_session, account_id)
    await insert_question(
        integration_session, account_id, conversation_id, status="pending"
    )
    # Another conversation may have its own pending question.
    await insert_question(
        integration_session, account_id, other_conversation, status="pending"
    )

    with pytest.raises(
        IntegrityError, match="agent_questions_pending_conversation_id_key"
    ):
        await insert_question(
            integration_session, account_id, conversation_id, status="pending"
        )


async def test_a_pending_question_may_have_a_stop_request(
    integration_session: AsyncSession,
) -> None:
    account_id, conversation_id = await conversation(integration_session)

    await insert_question(
        integration_session,
        account_id,
        conversation_id,
        status="pending",
        stop_requested_at=START,
    )


async def test_an_answered_question_with_a_stop_request_is_rejected(
    integration_session: AsyncSession,
) -> None:
    account_id, conversation_id = await conversation(integration_session)

    with pytest.raises(IntegrityError, match="agent_questions_stop_requested_check"):
        await insert_question(
            integration_session,
            account_id,
            conversation_id,
            status="answered",
            stop_requested_at=START,
            **answered(1),
        )


async def insert_record(
    session: AsyncSession, account_id: UUID, *, outcome: str
) -> None:
    await session.execute(
        text(
            "INSERT INTO agent_answer_records "
            "(id, account_id, created_at, outcome, duration_ms, tool_calls) "
            "VALUES (:id, :account_id, :created_at, :outcome, 0, 0)"
        ),
        {
            "id": uuid4(),
            "account_id": account_id,
            "created_at": START,
            "outcome": outcome,
        },
    )


async def test_a_stopped_answer_record_is_kept(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)

    await insert_record(integration_session, account_id, outcome="stopped")

    count = await integration_session.scalar(
        select(func.count())
        .select_from(agent_answer_records)
        .where(agent_answer_records.c.account_id == account_id)
    )
    assert count == 1


async def test_an_unknown_outcome_is_rejected(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)

    with pytest.raises(IntegrityError, match="agent_answer_records_outcome_check"):
        await insert_record(integration_session, account_id, outcome="cancelled")

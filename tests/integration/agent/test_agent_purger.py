"""The agent purger deletes one batch of one table per call (#426)."""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.bootstrap import create_agent_purger
from mosemo.agent.infrastructure.tables import (
    agent_answer_records,
    agent_conversations,
    agent_questions,
)
from tests.support.agent import add_answer_records, add_conversation, add_questions
from tests.support.purge import (
    EXPECTED_COUNTS,
    SEEDED_ROWS,
    count_rows,
    new_account,
    purge_counts,
)

pytestmark = pytest.mark.asyncio

OTHER_ROWS = 3


async def test_purge_answer_records_deletes_one_batch_per_call(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    await add_answer_records(session, account_id, SEEDED_ROWS)
    await add_answer_records(session, other_id, OTHER_ROWS)
    purger = create_agent_purger()

    counts = await purge_counts(
        lambda size: purger.purge_answer_records(session, account_id, batch_size=size)
    )

    assert counts == EXPECTED_COUNTS
    table = agent_answer_records
    assert await count_rows(session, table, account_id=account_id) == 0
    assert await count_rows(session, table, account_id=other_id) == OTHER_ROWS


async def test_purge_questions_deletes_one_batch_per_call(
    integration_session: AsyncSession,
) -> None:
    """The questions point to each other by `previous_question_id`; a batch
    that leaves a question whose previous one is gone does not fail."""
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    conversation_id = await add_conversation(session, account_id)
    await add_questions(session, account_id, conversation_id, SEEDED_ROWS)
    other_conversation = await add_conversation(session, other_id)
    await add_questions(session, other_id, other_conversation, OTHER_ROWS)
    purger = create_agent_purger()

    counts = await purge_counts(
        lambda size: purger.purge_questions(session, account_id, batch_size=size)
    )

    assert counts == EXPECTED_COUNTS
    table = agent_questions
    assert await count_rows(session, table, account_id=account_id) == 0
    assert await count_rows(session, table, account_id=other_id) == OTHER_ROWS
    # The conversation itself is left for its own step.
    assert await count_rows(session, agent_conversations, account_id=account_id) == 1


async def test_purge_conversations_deletes_one_batch_per_call(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    for _ in range(SEEDED_ROWS):
        await add_conversation(session, account_id)
    for _ in range(OTHER_ROWS):
        await add_conversation(session, other_id)
    purger = create_agent_purger()

    counts = await purge_counts(
        lambda size: purger.purge_conversations(session, account_id, batch_size=size)
    )

    assert counts == EXPECTED_COUNTS
    table = agent_conversations
    assert await count_rows(session, table, account_id=account_id) == 0
    assert await count_rows(session, table, account_id=other_id) == OTHER_ROWS

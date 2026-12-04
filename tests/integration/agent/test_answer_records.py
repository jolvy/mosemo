"""Answer records are stored one at a time without any text (#426)."""

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.domain.answer_records import AnswerOutcome, AnswerRecord
from mosemo.agent.infrastructure.answer_records import AnswerRecordRepository
from mosemo.agent.infrastructure.tables import agent_answer_records
from tests.support.purge import START, new_account

pytestmark = pytest.mark.asyncio


async def stored_row(session: AsyncSession, record: AnswerRecord) -> dict[str, object]:
    row = (
        (
            await session.execute(
                select(agent_answer_records).where(
                    agent_answer_records.c.id == record.id
                )
            )
        )
        .mappings()
        .one()
    )
    return dict(row)


async def test_a_record_without_an_answer_reads_back_without_model_or_tokens(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)
    record = AnswerRecord(
        account_id=account_id,
        created_at=START,
        outcome=AnswerOutcome.TIMEOUT,
        duration_ms=45000,
        tool_calls=3,
    )

    await AnswerRecordRepository().add(integration_session, record)
    integration_session.expunge_all()

    assert await stored_row(integration_session, record) == {
        "id": record.id,
        "account_id": account_id,
        "created_at": START,
        "outcome": AnswerOutcome.TIMEOUT,
        "model": None,
        "prompt_version": None,
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_tokens": None,
        "duration_ms": 45000,
        "tool_calls": 3,
    }


async def test_an_answered_record_keeps_its_model_and_token_counts(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)
    record = AnswerRecord(
        account_id=account_id,
        created_at=START,
        outcome=AnswerOutcome.ANSWERED,
        duration_ms=1800,
        tool_calls=2,
        model="openai:fake-model",
        prompt_version="v1",
        input_tokens=1200,
        output_tokens=150,
        cache_read_tokens=1000,
    )

    await AnswerRecordRepository().add(integration_session, record)
    integration_session.expunge_all()
    loaded = await integration_session.get(AnswerRecord, record.id)

    assert loaded is not None
    assert loaded is not record
    assert (
        loaded.outcome,
        loaded.model,
        loaded.prompt_version,
        loaded.input_tokens,
        loaded.output_tokens,
        loaded.cache_read_tokens,
    ) == (AnswerOutcome.ANSWERED, "openai:fake-model", "v1", 1200, 150, 1000)


async def test_an_unknown_outcome_is_rejected(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)

    with pytest.raises(IntegrityError, match="agent_answer_records_outcome_check"):
        await integration_session.execute(
            text(
                "INSERT INTO agent_answer_records "
                "(id, account_id, created_at, outcome, duration_ms, tool_calls) "
                "VALUES (gen_random_uuid(), :account_id, now(), 'unknown', 0, 0)"
            ),
            {"account_id": account_id},
        )

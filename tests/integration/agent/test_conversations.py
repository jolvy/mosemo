"""The conversation repository and list query on PostgreSQL (#427, #503)."""

import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from mosemo.agent.domain.conversations import (
    Answer,
    Conversation,
    QuestionStatus,
)
from mosemo.agent.infrastructure.conversations import (
    ConversationListQuery,
    ConversationRepository,
)
from mosemo.agent.infrastructure.tables import agent_answer_records, agent_questions
from tests.support.agent import add_answer_records
from tests.support.identity import delete_accounts
from tests.support.purge import START, new_account

pytestmark = pytest.mark.asyncio

EXPIRY = timedelta(seconds=90)
EVIDENCE: list[dict[str, object]] = [
    {
        "kind": "lapsePattern",
        "period": {"start": "2026-10-26", "end": "2026-11-01"},
        "lapseCount": 7,
        "targets": [{"name": "YouTube", "count": 4}],
    },
    {"kind": "targetTransitions", "count": 12, "shortDwellCount": 3},
]
repository = ConversationRepository()


def answer(minutes: int = 1, *, stopped: bool = False) -> Answer:
    return Answer(
        text="오후에 이탈이 많았습니다.",
        stopped=stopped,
        insufficient_evidence=True,
        evidence=EVIDENCE,
        answered_at=START + timedelta(minutes=minutes),
    )


async def new_conversation(
    session: AsyncSession, account_id: UUID, *, answered: bool
) -> Conversation:
    """A stored conversation whose first question is pending or answered."""
    conversation = Conversation(
        account_id=account_id, title="이번 주 집중", created_at=START
    )
    question = conversation.accept(
        question_id=uuid4(), text="이번 주 집중", accepted_at=START, expiry=EXPIRY
    )
    assert await repository.add_pending(session, conversation)
    if answered:
        conversation.attach_answer(
            question_id=question.id,
            accepted_at=START,
            answer=answer(),
            expiry=EXPIRY,
        )
        await repository.save(session, conversation)
    return conversation


async def reload(session: AsyncSession, conversation: Conversation) -> Conversation:
    session.expunge_all()
    loaded = await repository.find_locked(
        session, account_id=conversation.account_id, conversation_id=conversation.id
    )
    assert loaded is not None
    assert loaded is not conversation
    return loaded


async def test_pending_and_answered_questions_read_back_the_same(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)
    conversation = await new_conversation(
        integration_session, account_id, answered=True
    )
    pending = conversation.accept(
        question_id=uuid4(),
        text="어제는?",
        accepted_at=START + timedelta(minutes=2),
        expiry=EXPIRY,
    )
    assert await repository.add_pending(integration_session, conversation)

    loaded = await reload(integration_session, conversation)

    assert loaded.last_asked_at == START
    first, second = loaded.questions
    assert first.status is QuestionStatus.ANSWERED
    assert first.answer() == answer()
    assert first.previous_question_id is None
    assert second.id == pending.id
    assert second.status is QuestionStatus.PENDING
    assert second.previous_question_id == first.id
    assert (
        second.answer_text,
        second.insufficient_evidence,
        second.evidence,
        second.answered_at,
    ) == (None, None, None, None)

    loaded.attach_answer(
        question_id=pending.id,
        accepted_at=pending.accepted_at,
        answer=answer(minutes=3),
        expiry=EXPIRY,
    )
    await repository.save(integration_session, loaded)
    again = await reload(integration_session, loaded)

    assert again.questions[1].status is QuestionStatus.ANSWERED
    assert again.questions[1].answer() == answer(minutes=3)
    assert again.last_asked_at == pending.accepted_at


@pytest.mark.parametrize("stopped", [True, False])
async def test_a_stop_request_and_the_answer_after_it_read_back_the_same(
    integration_session: AsyncSession, *, stopped: bool
) -> None:
    account_id = await new_account(integration_session)
    conversation = await new_conversation(
        integration_session, account_id, answered=False
    )
    pending = conversation.questions[0]
    requested_at = START + timedelta(seconds=10)
    conversation.request_stop(question_id=pending.id, now=requested_at, expiry=EXPIRY)
    await repository.save(integration_session, conversation)

    loaded = await reload(integration_session, conversation)

    assert loaded.questions[0].stop_requested_at == requested_at
    assert loaded.questions[0].stopped is None

    loaded.attach_answer(
        question_id=pending.id,
        accepted_at=pending.accepted_at,
        answer=answer(stopped=stopped),
        expiry=EXPIRY,
    )
    await repository.save(integration_session, loaded)
    again = await reload(integration_session, loaded)

    question = again.questions[0]
    assert question.status is QuestionStatus.ANSWERED
    assert question.stopped is stopped
    assert question.stop_requested_at is None
    assert question.answer() == answer(stopped=stopped)


async def test_a_conversation_is_found_and_locked_by_its_question(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)
    other_account_id = await new_account(integration_session)
    conversation = await new_conversation(
        integration_session, account_id, answered=True
    )
    question_id = conversation.questions[0].id
    integration_session.expunge_all()

    found = await repository.find_locked_by_question(
        integration_session, account_id=account_id, question_id=question_id
    )
    of_other_account = await repository.find_locked_by_question(
        integration_session, account_id=other_account_id, question_id=question_id
    )

    assert found is not None
    assert found.id == conversation.id
    assert [question.id for question in found.questions] == [question_id]
    assert of_other_account is None
    assert (
        await repository.find_locked(
            integration_session,
            account_id=other_account_id,
            conversation_id=conversation.id,
        )
        is None
    )


async def test_an_expired_acceptance_is_replaced_in_one_save(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)
    conversation = await new_conversation(
        integration_session, account_id, answered=False
    )
    stale_id = conversation.questions[0].id
    loaded = await reload(integration_session, conversation)

    question = loaded.accept(
        question_id=uuid4(), text="다시", accepted_at=START + EXPIRY, expiry=EXPIRY
    )
    assert await repository.add_pending(integration_session, loaded)
    again = await reload(integration_session, loaded)

    assert [q.id for q in again.questions] == [question.id]
    assert stale_id != question.id


async def test_a_cancelled_acceptance_leaves_an_empty_conversation_to_delete(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)
    conversation = await new_conversation(
        integration_session, account_id, answered=False
    )
    question = conversation.questions[0]

    conversation.cancel(question_id=question.id, accepted_at=question.accepted_at)
    await repository.save(integration_session, conversation)
    loaded = await reload(integration_session, conversation)
    assert loaded.is_empty()
    await repository.delete(integration_session, loaded)

    assert (
        await repository.find_locked(
            integration_session,
            account_id=account_id,
            conversation_id=conversation.id,
        )
        is None
    )


async def test_deleting_a_conversation_keeps_the_answer_records(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)
    conversation = await new_conversation(
        integration_session, account_id, answered=True
    )
    await add_answer_records(integration_session, account_id, 2)

    await repository.delete(
        integration_session, await reload(integration_session, conversation)
    )

    questions = await integration_session.scalar(
        select(func.count())
        .select_from(agent_questions)
        .where(agent_questions.c.account_id == account_id)
    )
    records = await integration_session.scalar(
        select(func.count())
        .select_from(agent_answer_records)
        .where(agent_answer_records.c.account_id == account_id)
    )
    assert (questions, records) == (0, 2)
    assert (
        await repository.find_locked(
            integration_session,
            account_id=account_id,
            conversation_id=conversation.id,
        )
        is None
    )


async def test_the_list_skips_unanswered_conversations_and_puts_the_latest_first(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)
    other_account_id = await new_account(integration_session)
    older = await new_conversation(integration_session, account_id, answered=True)
    newer = await new_conversation(integration_session, account_id, answered=True)
    newer.last_asked_at = START + timedelta(hours=1)
    await repository.save(integration_session, newer)
    await new_conversation(integration_session, account_id, answered=False)
    await new_conversation(integration_session, other_account_id, answered=True)

    listed = await ConversationListQuery().list_asked(integration_session, account_id)

    assert [(item.id, item.last_asked_at) for item in listed] == [
        (newer.id, START + timedelta(hours=1)),
        (older.id, START),
    ]
    assert listed[0].title == "이번 주 집중"
    assert listed[0].created_at == START


async def test_of_two_sessions_accepting_in_one_conversation_only_one_inserts(
    integration_database_url: str,
) -> None:
    engine = create_async_engine(integration_database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    account_id: UUID | None = None
    try:
        async with session_factory() as setup_session:
            account_id = await new_account(setup_session)
            conversation = await new_conversation(
                setup_session, account_id, answered=True
            )
            await setup_session.commit()

        async def accept(session: AsyncSession, text: str) -> bool:
            loaded = await session.get(Conversation, conversation.id)
            assert loaded is not None
            loaded.accept(
                question_id=uuid4(),
                text=text,
                accepted_at=START + timedelta(minutes=5),
                expiry=EXPIRY,
            )
            return await repository.add_pending(session, loaded)

        async with session_factory() as first, session_factory() as second:
            assert await accept(first, "첫째")
            # The second insert waits on the pending index until the first ends.
            waiting = asyncio.create_task(accept(second, "둘째"))
            await asyncio.sleep(0.2)
            assert not waiting.done()
            await first.commit()
            assert await waiting is False
            await second.rollback()

        async with session_factory() as verification_session:
            texts = await verification_session.scalars(
                select(agent_questions.c.text)
                .where(agent_questions.c.conversation_id == conversation.id)
                .order_by(agent_questions.c.accepted_at)
            )
            assert texts.all() == ["이번 주 집중", "첫째"]
    finally:
        if account_id is not None:
            async with session_factory() as cleanup_session:
                await cleanup_session.execute(delete_accounts(account_id))
                await cleanup_session.commit()
        await engine.dispose()


async def test_a_pending_question_saved_by_a_plain_flush_meets_the_answer_check(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)
    conversation = await new_conversation(
        integration_session, account_id, answered=True
    )
    pending = conversation.accept(
        question_id=uuid4(),
        text="어제는?",
        accepted_at=START + timedelta(minutes=2),
        expiry=EXPIRY,
    )

    await repository.save(integration_session, conversation)
    loaded = await reload(integration_session, conversation)

    assert loaded.questions[1].id == pending.id
    assert loaded.questions[1].evidence is None


async def test_a_taken_question_identifier_is_not_inserted_in_a_new_conversation(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)
    taken = await new_conversation(integration_session, account_id, answered=True)
    conversation = Conversation(account_id=account_id, title="다시", created_at=START)
    conversation.accept(
        question_id=taken.questions[0].id,
        text="다시",
        accepted_at=START + timedelta(minutes=1),
        expiry=EXPIRY,
    )

    inserted = await repository.add_pending(integration_session, conversation)

    assert inserted is False
    # The caller deletes the empty conversation or rolls back.
    assert conversation.is_empty()
    loaded = await reload(integration_session, conversation)
    assert loaded.is_empty()

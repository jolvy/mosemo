"""The activity embedding store (#480 AC-4)."""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.labeling.infrastructure.embeddings import (
    AccountActivity,
    ActivityEmbedding,
    ActivityEmbeddingStore,
)
from mosemo.labeling.infrastructure.tables import (
    activity_label_confirmations,
    label_activity_embeddings,
)
from tests.support.purge import START, add_records, count_rows, new_account, new_device

MODEL = "test-model"


def vector(seed: int) -> list[float]:
    """768 values, not normalized, that float32 and their text form hold
    exactly (pgvector sends vectors to asyncpg as text)."""
    return [((seed + index) % 64) / 8 - 4 for index in range(768)]


def embedding(account_id: UUID, activity: str, seed: int = 1) -> ActivityEmbedding:
    return ActivityEmbedding(
        account_id=account_id, activity=activity, embedding=vector(seed), model=MODEL
    )


async def confirm(
    session: AsyncSession, account_id: UUID, activities: list[str | None]
) -> None:
    """One confirmation per activity, the later ones updated later."""
    device_id = await new_device(session, account_id)
    event_ids = await add_records(session, device_id, len(activities))
    await session.execute(
        insert(activity_label_confirmations),
        [
            {
                "id": uuid4(),
                "account_id": account_id,
                "first_event_id": event_id,
                "segment_version": "v1",
                "label_id": None,
                "confirmed_at": START,
                "updated_at": START + timedelta(minutes=minute),
                "activity": activity,
            }
            for minute, (event_id, activity) in enumerate(
                zip(event_ids, activities, strict=True)
            )
        ],
    )


@pytest.mark.asyncio
async def test_find_returns_the_stored_vector_or_none(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    store = ActivityEmbeddingStore()

    await store.add_all(session, [embedding(account_id, "코드 작성", seed=7)])

    assert await store.find(session, account_id, activity="코드 작성") == vector(7)
    assert await store.find(session, account_id, activity="회의") is None
    assert await store.find(session, uuid4(), activity="코드 작성") is None


@pytest.mark.asyncio
async def test_add_all_keeps_one_row_per_account_activity(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    store = ActivityEmbeddingStore()

    await store.add_all(
        session,
        [embedding(account_id, "코드 작성", 1), embedding(account_id, "코드 작성", 2)],
    )
    await store.add_all(
        session,
        [embedding(account_id, "코드 작성", 3), embedding(other_id, "코드 작성", 4)],
    )
    await store.add_all(session, [])

    table = label_activity_embeddings
    assert await count_rows(session, table, account_id=account_id) == 1
    assert await count_rows(session, table, account_id=other_id) == 1
    assert await store.find(session, account_id, activity="코드 작성") == vector(1)
    assert await store.find(session, other_id, activity="코드 작성") == vector(4)


@pytest.mark.asyncio
async def test_list_missing_reads_unembedded_activities_latest_first(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    store = ActivityEmbeddingStore()
    # Minutes 0..5: "회의" is confirmed twice, last at minute 4.
    await confirm(
        session, account_id, ["회의", "코드 작성", "문서", None, "회의", "메일"]
    )
    await store.add_all(session, [embedding(account_id, "문서")])

    missing = await store.list_missing(session, excluded_account_ids=[], limit=10)
    limited = await store.list_missing(session, excluded_account_ids=[], limit=2)

    assert missing == [
        AccountActivity(account_id=account_id, activity="메일"),
        AccountActivity(account_id=account_id, activity="회의"),
        AccountActivity(account_id=account_id, activity="코드 작성"),
    ]
    assert limited == missing[:2]


@pytest.mark.asyncio
async def test_list_missing_leaves_out_excluded_accounts_before_the_limit(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    excluded_id = await new_account(session)
    store = ActivityEmbeddingStore()
    await confirm(session, account_id, ["코드 작성"])
    # Confirmed later, so it would fill the limit if it were not excluded.
    await confirm(session, excluded_id, ["회의", "메일", "문서"])
    await session.execute(
        activity_label_confirmations.update()
        .where(activity_label_confirmations.c.account_id == excluded_id)
        .values(updated_at=START + timedelta(days=1))
    )

    missing = await store.list_missing(
        session, excluded_account_ids=[excluded_id], limit=1
    )

    assert missing == [AccountActivity(account_id=account_id, activity="코드 작성")]


@pytest.mark.asyncio
async def test_list_missing_ignores_another_accounts_embedding(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    store = ActivityEmbeddingStore()
    await confirm(session, account_id, ["코드 작성"])
    await store.add_all(session, [embedding(other_id, "코드 작성")])

    missing = await store.list_missing(session, excluded_account_ids=[], limit=10)

    assert AccountActivity(account_id=account_id, activity="코드 작성") in missing

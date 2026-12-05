from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.labeling.bootstrap import create_labeling_purger
from mosemo.labeling.domain.proposals import ActivityLabelProposalStatus
from mosemo.labeling.infrastructure.tables import (
    activity_label_confirmations,
    activity_label_proposals,
    label_activity_embeddings,
    label_suggestion_thresholds,
)
from tests.support.purge import (
    EXPECTED_COUNTS,
    SEEDED_ROWS,
    START,
    add_records,
    count_rows,
    new_account,
    new_device,
    purge_counts,
)

OTHER_ROWS = 3


async def seed_confirmations(
    session: AsyncSession, account_id: UUID, count: int
) -> None:
    event_ids = await add_records(session, await new_device(session, account_id), count)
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
                "updated_at": START,
            }
            for event_id in event_ids
        ],
    )


async def seed_proposals(session: AsyncSession, account_id: UUID, count: int) -> None:
    [event_id] = await add_records(session, await new_device(session, account_id), 1)
    await session.execute(
        insert(activity_label_proposals),
        [
            {
                "id": uuid4(),
                "account_id": account_id,
                "first_event_id": event_id,
                "segment_version": f"v{version}",
                "status": ActivityLabelProposalStatus.FAILED,
                "attempt_count": 3,
            }
            for version in range(count)
        ],
    )


@pytest.mark.asyncio
async def test_purge_label_confirmations_deletes_one_batch_per_call(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    await seed_confirmations(session, account_id, SEEDED_ROWS)
    await seed_confirmations(session, other_id, OTHER_ROWS)
    purger = create_labeling_purger()

    counts = await purge_counts(
        lambda size: purger.purge_label_confirmations(
            session, account_id, batch_size=size
        )
    )

    assert counts == EXPECTED_COUNTS
    table = activity_label_confirmations
    assert await count_rows(session, table, account_id=account_id) == 0
    assert await count_rows(session, table, account_id=other_id) == OTHER_ROWS


@pytest.mark.asyncio
async def test_purge_label_proposals_deletes_one_batch_per_call(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    await seed_proposals(session, account_id, SEEDED_ROWS)
    await seed_proposals(session, other_id, OTHER_ROWS)
    purger = create_labeling_purger()

    counts = await purge_counts(
        lambda size: purger.purge_label_proposals(session, account_id, batch_size=size)
    )

    assert counts == EXPECTED_COUNTS
    table = activity_label_proposals
    assert await count_rows(session, table, account_id=account_id) == 0
    assert await count_rows(session, table, account_id=other_id) == OTHER_ROWS


async def seed_threshold(session: AsyncSession, account_id: UUID) -> None:
    await session.execute(
        insert(label_suggestion_thresholds).values(
            account_id=account_id, value=0.7, evaluated_at=START
        )
    )


@pytest.mark.asyncio
async def test_purge_label_suggestion_thresholds_deletes_the_account_threshold(
    integration_session: AsyncSession,
) -> None:
    """AC-12: the account's threshold row goes; another account's stays."""
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    await seed_threshold(session, account_id)
    await seed_threshold(session, other_id)
    purger = create_labeling_purger()

    counts = await purge_counts(
        lambda size: purger.purge_label_suggestion_thresholds(
            session, account_id, batch_size=size
        )
    )

    assert counts == [1, 0, 0, 0]
    table = label_suggestion_thresholds
    assert await count_rows(session, table, account_id=account_id) == 0
    assert await count_rows(session, table, account_id=other_id) == 1


async def seed_embeddings(session: AsyncSession, account_id: UUID, count: int) -> None:
    await session.execute(
        insert(label_activity_embeddings),
        [
            {
                "id": uuid4(),
                "account_id": account_id,
                "activity": f"활동 {index}",
                "embedding": [0.0] * 768,
                "model": "test",
            }
            for index in range(count)
        ],
    )


@pytest.mark.asyncio
async def test_purge_label_activity_embeddings_deletes_one_batch_per_call(
    integration_session: AsyncSession,
) -> None:
    """AC-5: the account's embedding rows go; another account's stay."""
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    await seed_embeddings(session, account_id, SEEDED_ROWS)
    await seed_embeddings(session, other_id, OTHER_ROWS)
    purger = create_labeling_purger()

    counts = await purge_counts(
        lambda size: purger.purge_label_activity_embeddings(
            session, account_id, batch_size=size
        )
    )

    assert counts == EXPECTED_COUNTS
    table = label_activity_embeddings
    assert await count_rows(session, table, account_id=account_id) == 0
    assert await count_rows(session, table, account_id=other_id) == OTHER_ROWS

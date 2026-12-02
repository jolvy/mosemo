import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.labels.bootstrap import create_label_purger
from mosemo.labels.infrastructure.tables import labels
from tests.support.purge import (
    EXPECTED_COUNTS,
    SEEDED_ROWS,
    count_rows,
    new_account,
    purge_counts,
)


@pytest.mark.asyncio
async def test_purge_labels_deletes_one_batch_per_call(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    for owner, count in ((account_id, SEEDED_ROWS), (other_id, 3)):
        await session.execute(
            insert(labels),
            [{"account_id": owner, "display_name": f"label-{i}"} for i in range(count)],
        )
    purger = create_label_purger()

    counts = await purge_counts(
        lambda size: purger.purge_labels(session, account_id, batch_size=size)
    )

    assert counts == EXPECTED_COUNTS
    assert await count_rows(session, labels, account_id=account_id) == 0
    assert await count_rows(session, labels, account_id=other_id) == 3

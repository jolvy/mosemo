from datetime import date, timedelta
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.analytics.bootstrap import create_analytics_purger
from mosemo.analytics.domain.definition import CURRENT_DEFINITION
from mosemo.analytics.domain.stored_stats import StoredDailyStats
from mosemo.analytics.infrastructure.daily_stats import DailyStatsRepository
from mosemo.analytics.infrastructure.markers import RecomputeMarkerRepository
from mosemo.analytics.infrastructure.tables import (
    analytics_daily_markers,
    analytics_daily_stats,
)
from mosemo.shared.domain.timezones import Timezone
from tests.support.daily_stats import daily_stats
from tests.support.purge import (
    EXPECTED_COUNTS,
    SEEDED_ROWS,
    START,
    count_rows,
    new_account,
    purge_counts,
)

FIRST_DAY = date(2026, 11, 1)
OTHER_ROWS = 3


def days(count: int) -> list[date]:
    return [FIRST_DAY + timedelta(days=offset) for offset in range(count)]


async def seed_stats(session: AsyncSession, account_id: UUID, count: int) -> None:
    repository = DailyStatsRepository()
    for local_date in days(count):
        await repository.save_if_newer(
            session,
            StoredDailyStats(
                account_id=account_id,
                local_date=local_date,
                source_version=1,
                definition_version=CURRENT_DEFINITION.version,
                timezone=Timezone.ASIA_SEOUL,
                computed_at=START,
                stats=daily_stats(),
            ),
        )


async def seed_markers(session: AsyncSession, account_id: UUID, count: int) -> None:
    repository = RecomputeMarkerRepository()
    for local_date in days(count):
        await repository.upsert_source(
            session,
            account_id=account_id,
            local_date=local_date,
            eligible_at=START,
            now=START,
        )


@pytest.mark.asyncio
async def test_purge_daily_stats_deletes_one_batch_per_call(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    await seed_stats(session, account_id, SEEDED_ROWS)
    await seed_stats(session, other_id, OTHER_ROWS)
    purger = create_analytics_purger()

    counts = await purge_counts(
        lambda size: purger.purge_daily_stats(session, account_id, batch_size=size)
    )

    assert counts == EXPECTED_COUNTS
    table = analytics_daily_stats
    assert await count_rows(session, table, account_id=account_id) == 0
    assert await count_rows(session, table, account_id=other_id) == OTHER_ROWS


@pytest.mark.asyncio
async def test_purge_daily_markers_deletes_one_batch_per_call(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    await seed_markers(session, account_id, SEEDED_ROWS)
    await seed_markers(session, other_id, OTHER_ROWS)
    purger = create_analytics_purger()

    counts = await purge_counts(
        lambda size: purger.purge_daily_markers(session, account_id, batch_size=size)
    )

    assert counts == EXPECTED_COUNTS
    table = analytics_daily_markers
    assert await count_rows(session, table, account_id=account_id) == 0
    assert await count_rows(session, table, account_id=other_id) == OTHER_ROWS

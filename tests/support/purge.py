"""Seed rows for the per-context account purge tests (TC-9)."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import Table, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.infrastructure.tables import devices
from mosemo.observation.domain.activities import RecordType
from mosemo.observation.infrastructure.tables import activity_records
from mosemo.shared.domain.timezones import Timezone

BATCH_SIZE = 2
# Two and a half batches: the purge returns 2, 2, 1, then 0.
SEEDED_ROWS = 5
EXPECTED_COUNTS = [BATCH_SIZE, BATCH_SIZE, 1, 0]
START = datetime(2026, 11, 1, tzinfo=UTC)


async def new_account(session: AsyncSession) -> UUID:
    account = Account(provider=AccountProvider.KAKAO, provider_subject=str(uuid4()))
    session.add(account)
    await session.flush()
    return account.id


async def new_device(session: AsyncSession, account_id: UUID) -> UUID:
    device_id = uuid4()
    await session.execute(
        insert(devices).values(
            id=device_id, account_id=account_id, idempotency_key=uuid4()
        )
    )
    return device_id


async def add_records(session: AsyncSession, device_id: UUID, count: int) -> list[UUID]:
    event_ids = [uuid4() for _ in range(count)]
    await session.execute(
        insert(activity_records),
        [
            {
                "event_id": event_id,
                "device_id": device_id,
                "sequence": sequence,
                "record_type": RecordType.COLLECTION_STATE_CHANGED,
                "observed_at": START + timedelta(minutes=sequence),
                "timezone_id": Timezone.ASIA_SEOUL,
                "utc_offset_minutes": 540,
                "payload": {},
            }
            for sequence, event_id in enumerate(event_ids)
        ],
    )
    return event_ids


async def count_rows(session: AsyncSession, table: Table, **where: object) -> int:
    statement = select(func.count()).select_from(table)
    for column, value in where.items():
        statement = statement.where(table.c[column] == value)
    return await session.scalar(statement) or 0


async def purge_counts(purge: Callable[[int], Awaitable[int]]) -> list[int]:
    """Call the purge with `BATCH_SIZE` as many times as `EXPECTED_COUNTS` has."""
    return [await purge(BATCH_SIZE) for _ in EXPECTED_COUNTS]

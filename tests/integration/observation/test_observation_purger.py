from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.bootstrap import create_device_directory
from mosemo.observation.application.purge import ObservationPurger
from mosemo.observation.bootstrap import create_observation_purger
from mosemo.observation.domain.timeline import SegmentType
from mosemo.observation.infrastructure.tables import (
    activity_batch_receipts,
    activity_records,
    activity_timeline_segments,
    focus_session_pauses,
    focus_sessions,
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


def observation_purger() -> ObservationPurger:
    return create_observation_purger(devices=create_device_directory())


async def seed_segments(session: AsyncSession, account_id: UUID, count: int) -> None:
    device_id = await new_device(session, account_id)
    [event_id] = await add_records(session, device_id, 1)
    await session.execute(
        insert(activity_timeline_segments),
        [
            {
                "account_id": account_id,
                "segment_type": SegmentType.CAPTURE_GAP,
                "started_at": START + timedelta(minutes=minute),
                "ended_at": START + timedelta(minutes=minute + 1),
                "first_event_id": event_id,
                "first_device_id": device_id,
                "first_sequence": 0,
                "reason": "test",
            }
            for minute in range(count)
        ],
    )


async def seed_focus_sessions(
    session: AsyncSession, account_id: UUID, count: int
) -> list[UUID]:
    device_id = await new_device(session, account_id)
    session_ids = [uuid4() for _ in range(count)]
    await session.execute(
        insert(focus_sessions),
        [
            {
                "id": session_id,
                "account_id": account_id,
                "device_id": device_id,
                "started_at": START + timedelta(hours=hour),
                "target_seconds": 0,
            }
            for hour, session_id in enumerate(session_ids)
        ],
    )
    return session_ids


async def seed_receipts(session: AsyncSession, account_id: UUID, count: int) -> None:
    device_id = await new_device(session, account_id)
    await session.execute(
        insert(activity_batch_receipts),
        [
            {
                "account_id": account_id,
                "device_id": device_id,
                "batch_id": uuid4(),
                "fingerprint": "test",
                "results": [],
            }
            for _ in range(count)
        ],
    )


@pytest.mark.asyncio
async def test_purge_timeline_segments_deletes_one_batch_per_call(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    await seed_segments(session, account_id, SEEDED_ROWS)
    await seed_segments(session, other_id, OTHER_ROWS)
    purger = observation_purger()

    counts = await purge_counts(
        lambda size: purger.purge_timeline_segments(
            session, account_id, batch_size=size
        )
    )

    assert counts == EXPECTED_COUNTS
    table = activity_timeline_segments
    assert await count_rows(session, table, account_id=account_id) == 0
    assert await count_rows(session, table, account_id=other_id) == OTHER_ROWS


@pytest.mark.asyncio
async def test_purge_activity_records_deletes_one_batch_per_call(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    first_device = await new_device(session, account_id)
    second_device = await new_device(session, account_id)
    other_device = await new_device(session, other_id)
    await add_records(session, first_device, 3)
    await add_records(session, second_device, SEEDED_ROWS - 3)
    await add_records(session, other_device, OTHER_ROWS)
    purger = observation_purger()

    counts = await purge_counts(
        lambda size: purger.purge_activity_records(session, account_id, batch_size=size)
    )

    assert counts == EXPECTED_COUNTS
    for device_id in (first_device, second_device):
        assert await count_rows(session, activity_records, device_id=device_id) == 0
    assert (
        await count_rows(session, activity_records, device_id=other_device)
        == OTHER_ROWS
    )


@pytest.mark.asyncio
async def test_purge_activity_records_without_devices_deletes_nothing(
    integration_session: AsyncSession,
) -> None:
    account_id = await new_account(integration_session)
    purger = observation_purger()

    assert (
        await purger.purge_activity_records(
            integration_session, account_id, batch_size=2
        )
        == 0
    )


@pytest.mark.asyncio
async def test_purge_focus_sessions_deletes_one_batch_per_call_with_pauses(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    session_ids = await seed_focus_sessions(session, account_id, SEEDED_ROWS)
    other_ids = await seed_focus_sessions(session, other_id, OTHER_ROWS)
    await session.execute(
        insert(focus_session_pauses),
        [
            {
                "focus_session_id": session_id,
                "started_at": START + timedelta(hours=hour),
                "ended_at": START + timedelta(hours=hour, minutes=1),
            }
            for hour, session_id in enumerate([session_ids[0], other_ids[0]])
        ],
    )
    purger = observation_purger()

    counts = await purge_counts(
        lambda size: purger.purge_focus_sessions(session, account_id, batch_size=size)
    )

    assert counts == EXPECTED_COUNTS
    assert await count_rows(session, focus_sessions, account_id=account_id) == 0
    assert await count_rows(session, focus_sessions, account_id=other_id) == OTHER_ROWS
    pauses = focus_session_pauses
    assert await count_rows(session, pauses, focus_session_id=session_ids[0]) == 0
    assert await count_rows(session, pauses, focus_session_id=other_ids[0]) == 1


@pytest.mark.asyncio
async def test_purge_batch_receipts_deletes_one_batch_per_call(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id = await new_account(session)
    other_id = await new_account(session)
    await seed_receipts(session, account_id, SEEDED_ROWS)
    await seed_receipts(session, other_id, OTHER_ROWS)
    purger = observation_purger()

    counts = await purge_counts(
        lambda size: purger.purge_batch_receipts(session, account_id, batch_size=size)
    )

    assert counts == EXPECTED_COUNTS
    table = activity_batch_receipts
    assert await count_rows(session, table, account_id=account_id) == 0
    assert await count_rows(session, table, account_id=other_id) == OTHER_ROWS

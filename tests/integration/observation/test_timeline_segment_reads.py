"""Day and latest-observation reads: same rows as a full scan, without one."""

import json
import random
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.bootstrap import create_device_directory
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.devices import Device
from mosemo.observation.application.batches import ActivityBatch
from mosemo.observation.bootstrap import create_process_activity_batch
from mosemo.observation.domain.activities import ActivityRecord, RecordType
from mosemo.observation.domain.timeline import ActivityTimelineSegment, SegmentType
from mosemo.observation.infrastructure.tables import (
    activity_records,
    activity_timeline_segments,
)
from mosemo.observation.infrastructure.timeline_segments import (
    TimelineSegmentRepository,
)
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.domain.timezones import Timezone
from tests.support.clock import FakeClock

DAY_START = datetime(2026, 9, 13, 15, tzinfo=UTC)
DAY = timedelta(days=1)
DAY_SECONDS = 86_400
# Contexts of the observations; "gap" suspends collection instead.
A: dict[str, object] = {"kind": "opaque"}
B: dict[str, object] = {"kind": "detailed", "app": "B"}
GAP = "gap"

type Event = tuple[int, dict[str, object] | str]
"""Seconds from `DAY_START` and what the device recorded."""


async def account_with_devices(session: AsyncSession) -> tuple[UUID, list[UUID]]:
    account = Account(
        provider=AccountProvider.KAKAO, provider_subject=f"reads-{uuid4()}"
    )
    session.add(account)
    await session.flush()
    devices = [Device(account_id=account.id, idempotency_key=uuid4()) for _ in "12"]
    session.add_all(devices)
    await session.commit()
    return account.id, [device.id for device in devices]


def records_of(device_id: UUID, events: Sequence[Event]) -> list[ActivityRecord]:
    return [
        ActivityRecord(
            event_id=uuid4(),
            device_id=device_id,
            sequence=sequence,
            record_type=RecordType.COLLECTION_STATE_CHANGED
            if recorded == GAP
            else RecordType.ACTIVITY_OBSERVATION,
            observed_at=DAY_START + timedelta(seconds=seconds),
            timezone_id=Timezone.ASIA_SEOUL,
            utc_offset_minutes=540,
            payload={"state": "suspended", "reason": "sleep"}
            if recorded == GAP
            else {"context": recorded},
        )
        for sequence, (seconds, recorded) in enumerate(events)
    ]


async def process(
    session: AsyncSession, account_id: UUID, batches: list[list[ActivityRecord]]
) -> list[ActivityTimelineSegment]:
    """Project the batches as the Consumer does; return every stored segment."""
    last = max(record.observed_at for records in batches for record in records)
    use_case = create_process_activity_batch(
        devices=create_device_directory(),
        dispatcher=EventDispatcher(),
        clock=FakeClock(last + timedelta(seconds=1)),
    )
    for records in batches:
        await use_case.execute(
            session,
            account_id=account_id,
            batch=ActivityBatch(
                batch_id=uuid4(),
                device_id=records[0].device_id,
                fingerprint="",
                records=tuple(records),
            ),
        )
    return await TimelineSegmentRepository().list_account_segments(session, account_id)


def overlaps_day(segment: ActivityTimelineSegment, start: datetime) -> bool:
    """The day condition over stored times, without a lower bound on the start."""
    if segment.started_at >= start + DAY:
        return False
    if segment.ended_at is None:
        return segment.last_observed_at is None or segment.last_observed_at >= start
    if segment.ended_at == segment.started_at:
        return segment.started_at >= start
    return segment.ended_at > start


async def read_day(
    session: AsyncSession, account_id: UUID, start: datetime
) -> list[ActivityTimelineSegment]:
    return await TimelineSegmentRepository().list_date_segments(
        session, account_id=account_id, start=start, end=start + DAY
    )


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        pytest.param([(-30, A), (10, A), (20, B)], [-30, 20], id="crosses_day_start"),
        pytest.param([(-30, A), (0, B)], [0], id="ends_at_day_start"),
        pytest.param([(-30, A), (10, A)], [-30], id="open_activity_crosses"),
        pytest.param([(-30, A), (0, A)], [-30], id="open_activity_seen_at_day_start"),
        pytest.param([(-60, A), (-30, A)], [], id="open_activity_before_the_day"),
        pytest.param(
            [(-3 * DAY_SECONDS, A), (-3 * DAY_SECONDS + 9, GAP)],
            [-3 * DAY_SECONDS + 9],
            id="open_gap_from_days_ago",
        ),
        pytest.param(
            [(-3 * DAY_SECONDS, GAP), (50, A)],
            [-3 * DAY_SECONDS, 50],
            id="closed_gap_from_days_ago",
        ),
        pytest.param(
            [(-30, A), (-30, B), (10, B), (20, A)],
            [-30, 20],
            id="zero_seconds_beside_a_crossing_segment",
        ),
        pytest.param(
            [(-30, A), (-30, B), (-30, GAP)],
            [-30],
            id="zero_seconds_beside_an_open_gap",
        ),
        pytest.param(
            [(-30, A), (0, B), (0, A), (10, A)],
            [0, 0],
            id="zero_seconds_at_day_start",
        ),
        pytest.param(
            [(-DAY_SECONDS, A), (DAY_SECONDS, B)], [], id="no_segment_on_the_day"
        ),
        pytest.param([(DAY_SECONDS, A)], [], id="first_segment_after_the_day"),
    ],
)
@pytest.mark.asyncio
async def test_day_read_boundaries(
    integration_session: AsyncSession, events: list[Event], expected: list[int]
) -> None:
    account_id, devices = await account_with_devices(integration_session)
    stored = await process(
        integration_session, account_id, [records_of(devices[0], events)]
    )

    found = await read_day(integration_session, account_id, DAY_START)

    assert [s.started_at for s in found] == [
        DAY_START + timedelta(seconds=seconds) for seconds in expected
    ]
    assert found == [s for s in stored if overlaps_day(s, DAY_START)]


def random_batches(rng: random.Random, devices: list[UUID]) -> list[list[Any]]:
    """Five days of both devices around day starts, arriving out of order."""
    batches = []
    for device_id in devices:
        events: list[Event] = [
            (
                rng.randint(-2, 2) * DAY_SECONDS + rng.randint(-8, 8) * 20,
                rng.choice([A, A, B, B, GAP]),
            )
            for _ in range(40)
        ]
        records = records_of(device_id, sorted(events, key=lambda item: item[0]))
        batches += [records[i : i + 8] for i in range(0, len(records), 8)]
    rng.shuffle(batches)
    return batches


@pytest.mark.parametrize("seed", range(10))
@pytest.mark.asyncio
async def test_reads_match_a_full_scan_on_random_timelines(
    integration_session: AsyncSession, seed: int
) -> None:
    session = integration_session
    account_id, devices = await account_with_devices(session)
    stored = await process(
        session, account_id, random_batches(random.Random(seed), devices)
    )

    # What the lower bounds rely on.
    for earlier, later in pairwise(stored):
        assert earlier.ended_at is not None
        assert earlier.ended_at <= later.started_at
    for day in range(-4, 5):
        start = DAY_START + day * DAY
        assert await read_day(session, account_id, start) == [
            s for s in stored if overlaps_day(s, start)
        ], day
    assert await TimelineSegmentRepository().find_last_observed_at(
        session, account_id
    ) == max(s.last_observed_at for s in stored if s.last_observed_at is not None)


@pytest.mark.asyncio
async def test_last_observation_beside_a_zero_second_activity_and_an_open_gap(
    integration_session: AsyncSession,
) -> None:
    account_id, devices = await account_with_devices(integration_session)
    await process(
        integration_session,
        account_id,
        [records_of(devices[0], [(0, A), (0, B), (20, B), (30, GAP)])],
    )

    assert await TimelineSegmentRepository().find_last_observed_at(
        integration_session, account_id
    ) == DAY_START + timedelta(seconds=20)


async def segments_joined_to_originals(
    session: AsyncSession, account_id: UUID
) -> list[ActivityTimelineSegment]:
    """The order reads had while they joined each segment's first record."""
    segment_columns = activity_timeline_segments.c
    result = await session.scalars(
        select(ActivityTimelineSegment)
        .join(
            activity_records,
            segment_columns.first_event_id == activity_records.c.event_id,
        )
        .where(segment_columns.account_id == account_id)
        .order_by(
            segment_columns.started_at,
            activity_records.c.device_id,
            activity_records.c.sequence,
            activity_records.c.event_id,
        )
    )
    return list(result)


@pytest.mark.asyncio
async def test_reads_keep_the_original_order_without_joining_originals(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id, devices = await account_with_devices(session)
    low, high = sorted(devices)
    times = range(10, 710, 10)
    # Both devices start a segment at each time, and two of `low`'s own
    # observations share the last one.
    low_records = records_of(
        low, [(0, B), *((second, A) for second in times), (710, A), (710, B)]
    )
    high_records = records_of(high, [(second, B) for second in times])
    # Event ids run against (device, sequence), so they cannot stand in for it.
    records = [*low_records, *high_records]
    event_ids = sorted((uuid4() for _ in records), reverse=True)
    for record, event_id in zip(records, event_ids, strict=True):
        record.event_id = event_id
    await process(session, account_id, [high_records, low_records])
    expected = await segments_joined_to_originals(session, account_id)
    # Past one page, with the page boundary between two segments of one time.
    assert len(expected) == 143
    assert expected[127].started_at == expected[128].started_at

    statements: list[str] = []
    connection = await session.connection()
    event.listen(
        connection.sync_connection,
        "before_cursor_execute",
        lambda _conn, _cursor, statement, *_: statements.append(statement),
    )
    repository = TimelineSegmentRepository()

    assert await repository.list_account_segments(session, account_id) == expected
    assert (
        await repository.list_segment_range(session, account_id, start=DAY_START)
        == expected
    )
    assert await read_day(session, account_id, DAY_START) == expected
    assert (
        await repository.find_last_account_segment(session, account_id) == expected[-1]
    )
    assert statements
    assert not [sql for sql in statements if "activity_records" in sql]
    originals = {record.event_id: record for record in records}
    for segment in expected:
        first = originals[segment.first_event_id]
        assert segment.first_device_id == first.device_id
        assert segment.first_sequence == first.sequence


def add_past_segments(
    session: AsyncSession, account_id: UUID, device_id: UUID, *, seconds: range
) -> None:
    for record in records_of(device_id, [(second, A) for second in seconds]):
        record.sequence = 1_000_000 + int(
            (record.observed_at - DAY_START).total_seconds()
        )
        session.add(record)
        session.add(
            ActivityTimelineSegment(
                account_id=account_id,
                segment_type=SegmentType.ACTIVITY,
                started_at=record.observed_at,
                ended_at=record.observed_at + timedelta(seconds=10),
                first_event_id=record.event_id,
                first_device_id=record.device_id,
                first_sequence=record.sequence,
                last_event_id=record.event_id,
                last_observed_at=record.observed_at,
                context=A,
            )
        )


def rows_read(plan: dict[str, Any]) -> int:
    """Table rows the plan visits, whether or not a filter keeps them."""
    own = 0
    if "Relation Name" in plan:
        kept_and_removed = plan["Actual Rows"] + plan.get("Rows Removed by Filter", 0)
        own = round(kept_and_removed * plan["Actual Loops"])
    return own + sum(rows_read(child) for child in plan.get("Plans", []))


@pytest.mark.asyncio
async def test_rows_read_do_not_grow_with_past_segments(
    integration_session: AsyncSession,
) -> None:
    session = integration_session
    account_id, devices = await account_with_devices(session)
    await process(
        session,
        account_id,
        [records_of(devices[0], [(-30, A), (10, A), (20, B), (30, A)])],
    )
    connection = await session.connection()
    statements: list[tuple[str, Any]] = []
    event.listen(
        connection.sync_connection,
        "before_cursor_execute",
        lambda _conn, _cursor, statement, parameters, *_: statements.append(
            (statement, parameters)
        ),
    )

    async def rows_of_reads() -> list[int]:
        await session.flush()
        await session.execute(
            text("ANALYZE activity_timeline_segments, activity_records")
        )
        # A small table may be cheaper to scan whole; compare the index reads.
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        statements.clear()
        assert len(await read_day(session, account_id, DAY_START)) == 3
        await TimelineSegmentRepository().find_last_observed_at(session, account_id)
        reads = list(statements)
        assert len(reads) == 2
        rows = []
        for statement, parameters in reads:
            explained = await connection.exec_driver_sql(
                f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}", parameters
            )
            plan = explained.scalar_one()
            if isinstance(plan, str):
                plan = json.loads(plan)
            rows.append(rows_read(plan[0]["Plan"]))
        return rows

    add_past_segments(
        session, account_id, devices[1], seconds=range(-6_000, -3_000, 20)
    )
    few = await rows_of_reads()
    add_past_segments(
        session, account_id, devices[1], seconds=range(-60_000, -6_000, 20)
    )
    many = await rows_of_reads()

    assert many == few

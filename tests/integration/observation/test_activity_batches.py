import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mosemo.identity.bootstrap import (
    create_account_directory,
    create_device_directory,
)
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.devices import Device
from mosemo.observation.application.batches import TerminalBatchError
from mosemo.observation.domain.activities import (
    ActivityBatchReceipt,
    ActivityRecord,
)
from mosemo.observation.domain.focus_sessions import FocusSession
from mosemo.observation.domain.timeline import (
    ActivityTimelineBusyError,
    ProjectedActivity,
    project_events,
)
from mosemo.observation.infrastructure.activity_records import (
    ActivityRecordRepository,
)
from mosemo.observation.infrastructure.tables import (
    activity_batch_receipts,
    activity_records,
    activity_timeline_segments,
)
from mosemo.observation.infrastructure.timeline_segments import (
    TimelineSegmentRepository,
)
from mosemo.observation.presentation.activities.mappers import (
    ActivityRecordMapper,
    batch_fingerprint,
)
from mosemo.observation.presentation.activities.schemas import ActivityBatchRequest
from mosemo.observation.presentation.messages import ActivityRegistrationRequested
from mosemo.platform.clock import utc_now
from mosemo.shared.application.events import EventDispatcher
from tests.support.batches import process_batch
from tests.support.clock import FakeClock
from tests.support.identity import (
    delete_accounts,
)
from tests.support.observation import (
    ActivityService,
    batch,
    batch_executor,
    record,
)


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock(utc_now())


@pytest_asyncio.fixture
async def batch_db(integration_database_url) -> AsyncIterator:
    """Two accounts, each with a device, in isolated PostgreSQL."""
    engine = create_async_engine(integration_database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    accounts = []
    devices = []
    async with factory() as session:
        for _ in range(2):
            account = Account(
                provider=AccountProvider.KAKAO, provider_subject=f"batches-{uuid4()}"
            )
            session.add(account)
            await session.flush()
            device = Device(account_id=account.id, idempotency_key=uuid4())
            session.add(device)
            await session.flush()
            accounts.append(account.id)
            devices.append(device.id)
        await session.commit()
    try:
        yield factory, accounts, devices
    finally:
        async with factory() as session:
            await session.execute(delete_accounts(*accounts))
            await session.commit()
        await engine.dispose()


async def counts(factory, device):
    async with factory() as session:
        return tuple(
            [
                await session.scalar(
                    select(func.count())
                    .select_from(table)
                    .where(table.c.device_id == device)
                )
                for table in (activity_records, activity_batch_receipts)
            ]
        )


async def open_focus_session(factory, account_id, device_id, *, seconds=0):
    """An unfinished focus session that started `seconds` into the record day."""
    focus = FocusSession(
        id=uuid4(),
        account_id=account_id,
        device_id=device_id,
        started_at=datetime(2026, 9, 14, 0, 0, seconds, tzinfo=UTC),
        target_seconds=0,
    )
    async with factory() as session:
        session.add(focus)
        await session.commit()
    return str(focus.id)


@pytest.mark.asyncio
async def test_batch_winners_duplicates_gaps_lower_sequence_and_scoped_receipts(
    batch_db,
):
    factory, accounts, devices = batch_db
    first, later = record(10, 10), record(90, 90)
    conflicting = record(10, 15)
    payload = batch(devices[0], [first, first, conflicting, later])
    await process_batch(factory, accounts[0], payload)
    async with factory() as session:
        receipt = await session.get(
            ActivityBatchReceipt, (accounts[0], devices[0], UUID(payload["batchId"]))
        )
        assert [r["status"] for r in receipt.results] == [
            "stored",
            "duplicate",
            "sequence_rejected",
            "stored",
        ]
        assert receipt.fingerprint == batch_fingerprint(
            ActivityBatchRequest.model_validate(payload)
        )
        assert receipt.processed_at is not None
        assert await session.get(ActivityRecord, UUID(conflicting["eventId"])) is None
    await process_batch(factory, accounts[0], payload)
    assert await counts(factory, devices[0]) == (2, 1)
    lower = batch(devices[0], [record(0, 0), record(30, 30)])
    await process_batch(factory, accounts[0], lower)
    assert await counts(factory, devices[0]) == (4, 2)
    foreign = batch(
        devices[1], [record(0, 0, event_id=UUID(first["eventId"])), record(1, 1)]
    )
    await process_batch(factory, accounts[1], foreign)
    async with factory() as session:
        receipt = await session.get(
            ActivityBatchReceipt, (accounts[1], devices[1], UUID(foreign["batchId"]))
        )
        assert [r["status"] for r in receipt.results] == ["event_id_rejected", "stored"]
    changed = payload | {"records": [record(100, 100)]}
    with pytest.raises(TerminalBatchError, match="batch_content_conflict"):
        await process_batch(factory, accounts[0], changed)
    assert await counts(factory, devices[0]) == (4, 2)


@pytest.mark.asyncio
async def test_event_rejected_for_its_sequence_is_stored_later_in_the_same_batch(
    batch_db,
):
    factory, accounts, devices = batch_db
    await process_batch(factory, accounts[0], batch(devices[0], [record(0, 0)]))
    event_id = uuid4()
    results = await process_batch(
        factory,
        accounts[0],
        batch(
            devices[0],
            [record(0, 7, event_id=event_id), record(8, 8, event_id=event_id)],
        ),
    )
    assert [r["status"] for r in results] == [
        "sequence_rejected",
        "stored",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("links", ["unlinked", "alternating_focus_links"])
async def test_statement_count_does_not_grow_with_the_records_of_a_batch(
    batch_db, links
):
    factory, accounts, devices = batch_db
    focus = await open_focus_session(factory, accounts[0], devices[0])
    statements = []
    engine = factory.kw["bind"].sync_engine
    event.listen(
        engine,
        "before_cursor_execute",
        lambda _conn, _cursor, statement, *_: statements.append(statement),
    )

    async def statements_for(sequences):
        records = [record(i, i) for i in sequences]
        if links == "alternating_focus_links":
            # Alternating, so an insert split by the empty column would show.
            for linked in records[::2]:
                linked["focusSessionId"] = focus
        statements.clear()
        results = await process_batch(factory, accounts[0], batch(devices[0], records))
        assert {r["status"] for r in results} == {"stored"}
        return len(statements)

    # The account's first batch also runs the one-time legacy check.
    await statements_for(range(1))
    small = await statements_for(range(1, 3))
    large = await statements_for(range(3, 43))
    assert large == small


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("invalid", "error_code"),
    [
        ("unknown_session", "FocusSessionNotFoundError"),
        ("before_session_start", "FocusSessionInvalidTimeError"),
    ],
)
async def test_invalid_focus_link_among_valid_records_stores_nothing(
    batch_db, invalid, error_code
):
    factory, accounts, devices = batch_db
    focus = await open_focus_session(factory, accounts[0], devices[0], seconds=10)
    linked = {"focusSessionId": focus}
    records = {
        "unknown_session": [
            record(0, 0),
            record(1, 20) | linked,
            record(2, 30) | {"focusSessionId": str(uuid4())},
        ],
        "before_session_start": [
            record(0, 0),
            record(1, 5) | linked,
            record(2, 20) | linked,
        ],
    }[invalid]
    with pytest.raises(TerminalBatchError, match=error_code):
        await process_batch(factory, accounts[0], batch(devices[0], records))
    assert await counts(factory, devices[0]) == (0, 0)


@pytest.mark.asyncio
async def test_postgres_projection_failure_rolls_back_whole_batch_and_other_account_continues(
    batch_db, monkeypatch
):
    factory, accounts, devices = batch_db
    original = TimelineSegmentRepository.replace_account_segments

    async def fail_after_flush(self, db_session, **kwargs):
        await original(self, db_session, **kwargs)
        if kwargs["account_id"] == accounts[0]:
            await db_session.execute(text("SELECT 1/0"))

    monkeypatch.setattr(
        TimelineSegmentRepository, "replace_account_segments", fail_after_flush
    )
    payload = batch(devices[0], [record(0, 0), record(20, 20)])
    with pytest.raises(DBAPIError, match="division by zero"):
        await process_batch(factory, accounts[0], payload)
    assert await counts(factory, devices[0]) == (0, 0)
    async with factory() as session:
        assert (
            await TimelineSegmentRepository().list_account_segments(
                session, accounts[0]
            )
            == []
        )
    await process_batch(factory, accounts[1], batch(devices[1], [record(0, 0)]))
    assert await counts(factory, devices[1]) == (1, 1)


@pytest.mark.asyncio
async def test_append_and_past_replay_match_full_reference_and_stop_reading_suffix(
    batch_db, monkeypatch, fake_clock
):
    factory, accounts, devices = batch_db

    # Many changes exceed one page. Every point has distinct context, making
    # an unchanged closed segment a safe early convergence boundary.
    def context(index):
        return {
            "kind": "detailed",
            "app": {
                "bundleId": {"status": "absent"},
                "name": {"status": "captured", "value": str(index)},
            },
            "window": {"status": "absent"},
            "web": {"kind": "not_applicable"},
        }

    for start in range(0, 400, 200):
        payload = batch(
            devices[0],
            [record(i * 10, i, context=context(i)) for i in range(start, start + 200)],
        )
        await process_batch(factory, accounts[0], payload)
    pages = []
    original = ActivityRecordRepository.list_record_page

    async def counted(self, *args, **kwargs):
        page = await original(self, *args, **kwargs)
        pages.append(len(page))
        return page

    monkeypatch.setattr(ActivityRecordRepository, "list_record_page", counted)
    appended = batch(devices[0], [record(4000, 400, context=context(400))])
    await process_batch(factory, accounts[0], appended)
    assert pages == []
    async with factory() as session:
        before = await TimelineSegmentRepository().list_account_segments(
            session, accounts[0]
        )
    late = batch(
        devices[0],
        [
            record(105, 10.5, context=context("late")),
            record(106, 10.6, context=context("late")),
        ],
    )
    await process_batch(factory, accounts[0], late)
    assert pages == [128]
    async with factory() as session:
        source = await ActivityRecordRepository().list_account_records(
            session,
            await create_device_directory().list_device_ids(session, accounts[0]),
            from_observed_at=datetime(2026, 9, 14, tzinfo=UTC),
        )
        segments = await TimelineSegmentRepository().list_account_segments(
            session, accounts[0]
        )
    reference = project_events(source, now=fake_clock.now)
    for stored, expected in zip(segments, reference, strict=True):
        assert (stored.started_at, stored.ended_at, stored.first_event_id) == (
            expected.started_at,
            expected.ended_at,
            expected.first_event_id,
        )
        assert isinstance(expected, ProjectedActivity)
        assert stored.last_observed_at == expected.last_observed_at
        assert stored.last_event_id == expected.last_event_id
        assert stored.context == expected.context
    unchanged = {s.first_event_id: s.id for s in before if s.started_at.second > 15}
    assert all(
        s.id == unchanged[s.first_event_id]
        for s in segments
        if s.first_event_id in unchanged
    )


@pytest.mark.asyncio
async def test_regressing_clock_rolls_back_batch(batch_db):
    factory, accounts, devices = batch_db
    source = batch(devices[0], [record(10, 10), record(11, 5)])
    with pytest.raises(TerminalBatchError, match="projection_time_regression"):
        await process_batch(factory, accounts[0], source)
    assert await counts(factory, devices[0]) == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "seconds",
    [5, 150],
    ids=["earlier_than_stored_previous", "later_than_stored_next"],
)
async def test_regressing_clock_against_stored_records_rolls_back_batch(
    batch_db, seconds
):
    factory, accounts, devices = batch_db
    stored = batch(devices[0], [record(0, 10), record(10, 100)])
    await process_batch(factory, accounts[0], stored)
    # Sequence 5 sits between the stored records, so it must be observed between
    # them; the record after both is in order on its own.
    source = batch(devices[0], [record(11, 200), record(5, seconds)])
    with pytest.raises(TerminalBatchError, match="projection_time_regression"):
        await process_batch(factory, accounts[0], source)
    assert await counts(factory, devices[0]) == (2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "with_neighbours", [False, True], ids=["alone", "among_others"]
)
async def test_two_concurrent_transactions_reread_concurrent_event_id_winner(
    batch_db, monkeypatch, with_neighbours
):
    factory, accounts, devices = batch_db
    entered = asyncio.Event()
    release = asyncio.Event()
    arrivals = 0
    original = ActivityRecordRepository.create_many
    shared_event = uuid4()

    async def simultaneous(self, db_session, source):
        nonlocal arrivals
        arrivals += 1
        if arrivals == 2:
            entered.set()
        await release.wait()
        return await original(self, db_session, source)

    monkeypatch.setattr(ActivityRecordRepository, "create_many", simultaneous)
    first_records = [record(0, 0, event_id=shared_event)]
    second_records = [record(0, 1, event_id=shared_event)]
    if with_neighbours:
        # The shared record sits between two records that nobody competes for.
        for records in (first_records, second_records):
            records.insert(0, record(1, 10))
            records.append(record(2, 20))
    first_source = batch(devices[0], first_records)
    second_source = batch(devices[1], second_records)
    processing = asyncio.gather(
        process_batch(factory, accounts[0], first_source),
        process_batch(factory, accounts[1], second_source),
    )
    await asyncio.wait_for(entered.wait(), 3)
    release.set()
    await asyncio.wait_for(processing, 5)
    async with factory() as session:
        receipts = [
            await session.get(
                ActivityBatchReceipt, (owner, device, UUID(source["batchId"]))
            )
            for owner, device, source in zip(
                accounts, devices, [first_source, second_source], strict=True
            )
        ]
        winner = await session.get(ActivityRecord, shared_event)
        assert winner is not None
        assert winner.device_id in devices
        # Only the shared record of the losing batch is rejected, and each
        # receipt keeps the order of its batch.
        for receipt, source in zip(
            receipts, [first_source, second_source], strict=True
        ):
            assert receipt.results == [
                {
                    "eventId": item["eventId"],
                    "status": "event_id_rejected"
                    if item["eventId"] == str(shared_event)
                    and receipt.device_id != winner.device_id
                    else "stored",
                }
                for item in source["records"]
            ]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_batch", ["append", "late", "duplicate", "rollback"])
async def test_first_receipt_rebuilds_legacy_tie_order_before_incremental_processing(
    batch_db, monkeypatch, first_batch, fake_clock
):
    factory, accounts, devices = batch_db

    def context(name):
        return {
            "kind": "detailed",
            "app": {
                "bundleId": {"status": "absent"},
                "name": {"status": "captured", "value": name},
            },
            "window": {"status": "absent"},
            "web": {"kind": "not_applicable"},
        }

    legacy = ActivityBatchRequest.model_validate(
        batch(
            devices[0],
            [
                record(10, 0, context=context("B")),
                record(0, 0, context=context("A")),
                record(20, 10, context=context("A")),
                record(30, 100, context=context("C")),
                record(50, 200, context=context("F")),
                record(40, 200, context=context("E")),
                record(60, 210, context=context("E")),
            ],
        )
    )
    async with factory() as session:
        records = ActivityRecordRepository()
        segments = TimelineSegmentRepository()
        stored: list[ActivityRecord] = []
        for source in legacy.activity_records():
            inserted, created = await records.get_or_create(
                session, ActivityRecordMapper().to_entity(source)
            )
            assert created
            stored.append(inserted)
        # Legacy ties followed received_at: B before A, and F before E.
        await segments.replace_account_segments(
            session,
            account_id=accounts[0],
            projected=project_events(stored, now=fake_clock.now),
            existing=[],
            event_observed_at=stored[-1].observed_at,
        )
        await session.commit()
        original = await segments.list_account_segments(session, accounts[0])
        unchanged_id = next(s.id for s in original if s.context == context("C"))

    def shape(segment):
        return (
            segment.started_at,
            segment.ended_at,
            segment.first_event_id,
            segment.last_event_id,
            segment.last_observed_at,
            segment.context,
        )

    async def assert_matches_full_replay():
        async with factory() as session:
            source = await ActivityRecordRepository().list_account_records(
                session,
                await create_device_directory().list_device_ids(session, accounts[0]),
                from_observed_at=stored[0].observed_at,
            )
            segments = await TimelineSegmentRepository().list_account_segments(
                session, accounts[0]
            )
        reference = project_events(source, now=fake_clock.now)
        assert [shape(s) for s in segments] == [shape(s) for s in reference]
        assert next(s.id for s in segments if s.context == context("C")) == unchanged_id

    first = {
        "append": record(70, 220, context=context("E")),
        "late": record(15, 5, context=context("A")),
        "duplicate": legacy.records[0].model_dump(mode="json", by_alias=True),
        "rollback": record(70, 220, context=context("E")),
    }[first_batch]
    payload = batch(devices[0], [first])
    original_insert = ActivityRecordRepository.create_many
    if first_batch == "rollback":

        async def fail_insert(self, db_session, source):
            raise RuntimeError("controlled failure after legacy rebuild")

        monkeypatch.setattr(ActivityRecordRepository, "create_many", fail_insert)
    if first_batch == "rollback":
        with pytest.raises(RuntimeError, match="controlled failure"):
            await process_batch(factory, accounts[0], payload)
        assert await counts(factory, devices[0]) == (len(stored), 0)
        async with factory() as session:
            rolled_back = await TimelineSegmentRepository().list_account_segments(
                session, accounts[0]
            )
        assert [(s.id, shape(s)) for s in rolled_back] == [
            (s.id, shape(s)) for s in original
        ]
        monkeypatch.setattr(ActivityRecordRepository, "create_many", original_insert)
    await process_batch(factory, accounts[0], payload)
    assert await counts(factory, devices[0]) == (
        len(stored) + (first_batch != "duplicate"),
        1,
    )
    await assert_matches_full_replay()

    pages = []
    original_page = ActivityRecordRepository.list_record_page

    async def counted(self, *args, **kwargs):
        pages.append(kwargs)
        return await original_page(self, *args, **kwargs)

    monkeypatch.setattr(ActivityRecordRepository, "list_record_page", counted)
    for following in [
        payload,
        batch(devices[0], [record(80, 230, context=context("E"))]),
    ]:
        await process_batch(factory, accounts[0], following)
        assert pages == []
    await assert_matches_full_replay()


@pytest.mark.asyncio
async def test_first_receipt_detects_legacy_clock_regression_without_rewriting_raw(
    batch_db,
):
    from mosemo.observation.domain.activities import RecordType
    from mosemo.shared.domain.timezones import Timezone

    factory, accounts, devices = batch_db
    async with factory() as session:
        for sequence, second in [(0, 10), (1, 5)]:
            session.add(
                ActivityRecord(
                    event_id=uuid4(),
                    device_id=devices[0],
                    sequence=sequence,
                    record_type=RecordType.ACTIVITY_OBSERVATION,
                    observed_at=datetime(2026, 9, 14, 0, 0, second, tzinfo=UTC),
                    timezone_id=Timezone.ASIA_SEOUL,
                    utc_offset_minutes=540,
                    payload={"context": {"kind": "opaque"}},
                )
            )
        await session.commit()
    payload = batch(devices[0], [record(2, 20)])
    with pytest.raises(TerminalBatchError, match="projection_time_regression"):
        await process_batch(factory, accounts[0], payload)
    assert await counts(factory, devices[0]) == (2, 0)


@pytest.mark.asyncio
async def test_normalized_retry_and_conflict_preserve_receipt_and_timeline(
    batch_db,
):
    factory, accounts, devices = batch_db
    payload = batch(devices[0], [record(0, 0), record(1, 10)])

    async def snapshot():
        async with factory() as session:
            receipt = await session.get(
                ActivityBatchReceipt,
                (accounts[0], devices[0], UUID(payload["batchId"])),
            )
            segments = await TimelineSegmentRepository().list_account_segments(
                session, accounts[0]
            )
            return (
                receipt.fingerprint,
                receipt.results,
                receipt.processed_at,
                [(s.id, s.started_at, s.ended_at) for s in segments],
            )

    first = await process_batch(factory, accounts[0], payload)
    original = await snapshot()
    # Different wire bytes and equivalent validated timestamps have the same hash.
    normalized = payload | {
        "records": [
            item | {"observedAt": item["observedAt"].replace("Z", ".000000Z")}
            for item in payload["records"]
        ]
    }
    retry = await process_batch(
        factory,
        accounts[0],
        ActivityBatchRequest.model_validate_json(
            json.dumps(normalized, indent=2, sort_keys=True)
        ),
    )
    assert retry == first
    assert await snapshot() == original
    for changed in [
        payload | {"records": list(reversed(payload["records"]))},
        payload | {"records": [record(2, 20)]},
    ]:
        with pytest.raises(TerminalBatchError, match="batch_content_conflict"):
            await process_batch(factory, accounts[0], changed)
        assert await snapshot() == original
    assert await counts(factory, devices[0]) == (2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_first", [False, True])
async def test_processing_serializes_until_commit_or_rollback(
    batch_db, monkeypatch, fail_first
):
    from mosemo.observation.application.batches import ActivityBatchProcessor
    from mosemo.platform.database.persistence import account_lock_key

    factory, accounts, devices = batch_db
    entered, release = asyncio.Event(), asyncio.Event()
    original = ActivityBatchProcessor.process
    calls = []

    async def held(self, db_session, *, account_id, batch):
        calls.append(batch.batch_id)
        result = await original(self, db_session, account_id=account_id, batch=batch)
        if len(calls) == 1:
            entered.set()
            await release.wait()
            if fail_first:
                raise RuntimeError("rollback first request")
        return result

    monkeypatch.setattr(ActivityBatchProcessor, "process", held)
    first = asyncio.create_task(
        process_batch(factory, accounts[0], batch(devices[0], [record(0, 0)]))
    )
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        second = asyncio.create_task(
            process_batch(factory, accounts[0], batch(devices[0], [record(1, 10)]))
        )
        key = account_lock_key(accounts[0])
        # Wait for PostgreSQL itself to confirm the second request is blocked.
        async with asyncio.timeout(2), factory() as observer:
            while not await observer.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                    "AND classid::bigint = :high AND objid::bigint = :low "
                    "AND NOT granted)"
                ),
                {"high": (key >> 32) & 0xFFFFFFFF, "low": key & 0xFFFFFFFF},
            ):
                await asyncio.sleep(0.01)
        assert len(calls) == 1
        assert not second.done()
        assert await counts(factory, devices[0]) == (0, 0)
        release.set()
        if fail_first:
            with pytest.raises(RuntimeError, match="rollback first request"):
                await first
        else:
            await first
        await second
        assert len(calls) == 2
        assert await counts(factory, devices[0]) == ((1, 1) if fail_first else (2, 2))
    finally:
        release.set()
        await asyncio.gather(
            first, *([second] if second else []), return_exceptions=True
        )


@pytest.mark.asyncio
async def test_processing_lock_timeout_stores_nothing_and_releases_transaction(
    batch_db,
):
    factory, accounts, devices = batch_db
    payload = batch(devices[0], [record(0, 0)])
    async with factory() as holder, holder.begin():
        await TimelineSegmentRepository().lock_timeline(holder, accounts[0])
        with pytest.raises(ActivityTimelineBusyError):
            await asyncio.wait_for(process_batch(factory, accounts[0], payload), 5)
        assert await counts(factory, devices[0]) == (0, 0)
    await process_batch(factory, accounts[0], payload)
    assert await counts(factory, devices[0]) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["projection", "commit"])
async def test_executor_rollback_raw_projection_and_receipt(
    batch_db, monkeypatch, failure, fake_clock
):
    from sqlalchemy import event

    from mosemo.entrypoints.consumer.activity_batches import BatchProcessingExecutor
    from mosemo.observation.application.batches import ActivityBatchProcessor
    from mosemo.observation.bootstrap import create_process_activity_batch
    from mosemo.observation.domain.timeline import ActivityTimelineSegment
    from mosemo.observation.presentation.messages import ActivityRegistrationRequested

    factory, accounts, devices = batch_db
    payload = ActivityBatchRequest.model_validate(batch(devices[0], [record(0, 0)]))
    original = ActivityBatchProcessor._project

    async def fail_projection(self, *args, **kwargs):
        await original(self, *args, **kwargs)
        raise RuntimeError("injected projection failure")

    def fail_commit(session):
        raise RuntimeError("injected commit failure")

    if failure == "projection":
        monkeypatch.setattr(ActivityBatchProcessor, "_project", fail_projection)
    else:
        event.listen(factory.class_.sync_session_class, "before_commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match=f"injected {failure} failure"):
            await BatchProcessingExecutor(
                factory,
                process_batch=create_process_activity_batch(
                    devices=create_device_directory(),
                    dispatcher=EventDispatcher(),
                    clock=fake_clock,
                ),
            ).execute(ActivityRegistrationRequested.from_batch(accounts[0], payload))
        assert await counts(factory, devices[0]) == (0, 0)
        async with factory() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(ActivityTimelineSegment)
                    .where(activity_timeline_segments.c.account_id == accounts[0])
                )
                == 0
            )
    finally:
        if failure == "commit":
            event.remove(
                factory.class_.sync_session_class, "before_commit", fail_commit
            )


RECORD_DAY_START = datetime(2026, 9, 14, tzinfo=UTC)
NO_WINDOW = {"window": {"status": "absent"}, "web": {"kind": "not_applicable"}}


def record_app(name):
    return {
        "bundleId": {"status": "captured", "value": f"com.example.{name}"},
        "name": {"status": "captured", "value": name},
    }


async def process_at(factory, account_id, device_id, records, *, seconds):
    """Run the Consumer's executor `seconds` into the record day."""
    payload = ActivityBatchRequest.model_validate(batch(device_id, records))
    clock = FakeClock(RECORD_DAY_START + timedelta(seconds=seconds))
    await batch_executor(factory, clock=clock).execute(
        ActivityRegistrationRequested.from_batch(account_id, payload)
    )


async def read_segments(factory, account_id, *, seconds):
    """Read the record day's timeline `seconds` into it."""
    async with factory() as session:
        segments = await ActivityService(
            session=session,
            devices=create_device_directory(),
            accounts=create_account_directory(),
            clock=FakeClock(RECORD_DAY_START + timedelta(seconds=seconds)),
        ).get_timeline(account_id=account_id, date=date(2026, 9, 14))
    return [
        (item["startedAt"], item["endedAt"], item["context"])
        for item in (
            segment.model_dump(mode="json", by_alias=True) for segment in segments
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("processed_after", [30, 90, 130])
async def test_in_progress_window_result_does_not_depend_on_processing_time(
    batch_db, processed_after
):
    factory, accounts, devices = batch_db
    switched = {"kind": "detailed", "app": record_app("Notes"), **NO_WINDOW}
    editor = {"kind": "detailed", "app": record_app("Editor"), **NO_WINDOW}
    await process_at(
        factory,
        accounts[0],
        devices[0],
        [
            record(1, 0, context=editor),
            record(2, 10, context=editor),
            record(3, 30, context=switched),
        ],
        seconds=30 + processed_after,
    )

    assert await read_segments(factory, accounts[0], seconds=30 + 121) == [
        ("2026-09-14T00:00:00Z", "2026-09-14T00:00:30Z", editor),
        ("2026-09-14T00:00:30Z", "2026-09-14T00:00:30Z", switched),
    ]


@pytest.mark.asyncio
async def test_in_progress_window_batch_still_splits_after_the_observation_gap(
    batch_db,
):
    factory, accounts, devices = batch_db
    await process_at(
        factory,
        accounts[0],
        devices[0],
        [record(1, 0), record(2, 30)],
        seconds=30 + 90,
    )

    await process_at(
        factory, accounts[0], devices[0], [record(3, 30 + 90)], seconds=30 + 90
    )

    segments = await read_segments(factory, accounts[0], seconds=30 + 90)
    assert [(started_at, ended_at) for started_at, ended_at, _ in segments] == [
        ("2026-09-14T00:00:00Z", "2026-09-14T00:00:30Z"),
        ("2026-09-14T00:02:00Z", None),
    ]

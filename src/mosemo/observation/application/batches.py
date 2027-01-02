"""Activity batch processing inside the transaction its use case opens."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.public import AccountDirectory, DeviceDirectory
from mosemo.observation.application.acceptance import AcceptanceClock
from mosemo.observation.application.focus_sessions import FocusSessionLinks
from mosemo.observation.application.ports import (
    ActivityBatchPublisher,
    ActivityDeliveryUnavailableError,
)
from mosemo.observation.domain.activities import (
    ActivityDeviceNotFoundError,
    ActivityRecord,
    ActivityRecordOutsideAcceptanceWindowError,
)
from mosemo.observation.domain.focus_sessions import (
    FocusSessionInvalidTimeError,
    FocusSessionNotFoundError,
)
from mosemo.observation.domain.timeline import (
    ActivityTimelineSegment,
    ProjectedActivity,
    ProjectedGap,
    ProjectedSegment,
    ProjectionError,
    SegmentType,
    TimelineProjection,
    observation_key,
)
from mosemo.observation.infrastructure.activity_records import (
    ActivityRecordRepository,
)
from mosemo.observation.infrastructure.batch_receipts import BatchReceiptRepository
from mosemo.observation.infrastructure.focus_sessions import FocusSessionRepository
from mosemo.observation.infrastructure.timeline_segments import (
    TimelineSegmentRepository,
)
from mosemo.platform.database.transactions import (
    read_snapshot,
    record_event,
    unit_of_work,
)
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.application.use_case import UseCase


class TerminalBatchError(Exception):
    """Safe diagnostic code only; never include source text or tracebacks."""


@dataclass(frozen=True, slots=True)
class ActivityBatch:
    """One device's records to process, with the fingerprint of their content."""

    batch_id: UUID
    device_id: UUID
    fingerprint: str
    records: tuple[ActivityRecord, ...]


@dataclass(frozen=True, slots=True)
class ActivityBatchSummary:
    """What acceptance checks of a batch: its device and, in batch order, the
    observation time of each record.
    """

    device_id: UUID
    observed_at: tuple[datetime, ...]


def segment_seed(segment: ActivityTimelineSegment) -> ProjectedSegment:
    if segment.segment_type is SegmentType.ACTIVITY:
        assert segment.last_event_id is not None
        assert segment.last_observed_at is not None
        assert segment.context is not None
        # Silence closure is derived; the next observation can extend it.
        return ProjectedActivity(
            segment.started_at,
            segment.first_event_id,
            segment.first_device_id,
            segment.first_sequence,
            segment.last_event_id,
            segment.last_observed_at,
            segment.context,
        )
    assert segment.reason is not None
    return ProjectedGap(
        segment.started_at,
        segment.first_event_id,
        segment.first_device_id,
        segment.first_sequence,
        segment.reason,
    )


@dataclass(frozen=True, slots=True)
class _AccountScope:
    """The account being projected, its devices, and the processing time."""

    account_id: UUID
    device_ids: Sequence[UUID]
    now: datetime


class ActivityBatchProcessor:
    """Stores a batch, its receipt and its projection.

    Stateless; runs inside the transaction its use case opened and takes that
    use case's `db_session` as the first argument.
    """

    def __init__(self, *, clock: Clock, devices: DeviceDirectory) -> None:
        self._clock = clock
        self._devices = devices
        self._records = ActivityRecordRepository()
        self._segments = TimelineSegmentRepository()
        self._receipts = BatchReceiptRepository()
        self._focus_sessions = FocusSessionLinks(
            focus_sessions=FocusSessionRepository()
        )

    async def process(
        self, db_session: AsyncSession, *, account_id: UUID, batch: ActivityBatch
    ) -> list[dict[str, str]]:
        now = self._clock()
        await self._ensure_device_owned(
            db_session, account_id=account_id, device_id=batch.device_id
        )
        initialized = await self._receipts.has_for_account(db_session, account_id)
        claimed = await self._receipts.claim(
            db_session,
            account_id=account_id,
            device_id=batch.device_id,
            batch_id=batch.batch_id,
            fingerprint=batch.fingerprint,
        )
        if claimed is None:
            return await self._winner_results(
                db_session, account_id=account_id, batch=batch
            )
        scope = _AccountScope(
            account_id=account_id,
            device_ids=await self._devices.list_device_ids(db_session, account_id),
            now=now,
        )
        latest = await self._initialize_account(
            db_session, scope, initialized=initialized
        )
        adopted, results = await self._store_records(
            db_session, account_id=account_id, batch=batch
        )
        await self._ensure_device_order(db_session, adopted)
        if adopted:
            try:
                await self._project(db_session, scope, adopted=adopted, latest=latest)
            except ProjectionError:
                raise TerminalBatchError("projection_time_regression") from None
        claimed.results = results
        await db_session.flush()
        return results

    async def _ensure_device_owned(
        self, db_session: AsyncSession, *, account_id: UUID, device_id: UUID
    ) -> None:
        owned = await self._devices.find_owned(
            db_session, account_id=account_id, device_id=device_id
        )
        if owned is None:
            raise TerminalBatchError("device_not_owned")

    async def _winner_results(
        self, db_session: AsyncSession, *, account_id: UUID, batch: ActivityBatch
    ) -> list[dict[str, str]]:
        winner = await self._receipts.find(
            db_session,
            account_id=account_id,
            device_id=batch.device_id,
            batch_id=batch.batch_id,
        )
        if winner is None:
            raise RuntimeError("receipt winner missing")
        if winner.fingerprint != batch.fingerprint:
            raise TerminalBatchError("batch_content_conflict")
        return winner.results

    async def _initialize_account(
        self, db_session: AsyncSession, scope: _AccountScope, *, initialized: bool
    ) -> ActivityRecord | None:
        if not initialized and not await self._records.is_account_clock_monotone(
            db_session, scope.device_ids
        ):
            raise TerminalBatchError("projection_time_regression")
        latest = await self._records.find_latest_account_record(
            db_session, scope.device_ids
        )
        if not initialized and latest is not None:
            await self._rebuild_legacy_projection(db_session, scope, latest=latest)
        return latest

    async def _store_records(
        self, db_session: AsyncSession, *, account_id: UUID, batch: ActivityBatch
    ) -> tuple[list[ActivityRecord], list[dict[str, str]]]:
        created = await self._create_free_records(
            db_session, account_id=account_id, batch=batch
        )
        adopted = []
        results = []
        for record in batch.records:
            stored, status = created.pop(_unique_keys(record), None), "stored"
            if stored is None:
                # Taken keys, repeats inside the batch and lost insert races.
                stored, status = await self._store_record(
                    db_session, account_id=account_id, record=record
                )
            if stored is not None:
                adopted.append(stored)
            results.append({"eventId": str(record.event_id), "status": status})
        return adopted, results

    async def _create_free_records(
        self, db_session: AsyncSession, *, account_id: UUID, batch: ActivityBatch
    ) -> dict[tuple[UUID, int], ActivityRecord]:
        """Insert the records whose keys nobody holds yet, in one statement."""
        taken = await self._records.list_taken(
            db_session, device_id=batch.device_id, records=batch.records
        )
        event_ids = {r.event_id for r in taken}
        sequences = {r.sequence for r in taken if r.device_id == batch.device_id}
        free = []
        for record in batch.records:
            if record.event_id not in event_ids and record.sequence not in sequences:
                free.append(record)
            # A record that shares a key with an earlier one, stored or not, must
            # be decided after it.
            event_ids.add(record.event_id)
            sequences.add(record.sequence)
        await self._validate_focus_sessions(
            db_session, account_id=account_id, records=free
        )
        created = await self._records.create_many(db_session, free)
        return {_unique_keys(r): r for r in created}

    async def _store_record(
        self, db_session: AsyncSession, *, account_id: UUID, record: ActivityRecord
    ) -> tuple[ActivityRecord | None, str]:
        # Processed IDs are immutable. Pre-reads do not replace INSERT's
        # unique constraints: a concurrent winner comes back from get_or_create.
        status = await self._rejection_status(db_session, record)
        if status is not None:
            return None, status
        await self._validate_focus_sessions(
            db_session, account_id=account_id, records=[record]
        )
        stored, created = await self._records.get_or_create(db_session, record)
        if created:
            return stored, "stored"
        return None, _conflict_status(record, stored)

    async def _rejection_status(
        self, db_session: AsyncSession, record: ActivityRecord
    ) -> str | None:
        event = await self._records.find_by_event_id(db_session, record.event_id)
        if event is None:
            event = await self._records.find_by_device_sequence(
                db_session, device_id=record.device_id, sequence=record.sequence
            )
        return None if event is None else _conflict_status(record, event)

    async def _validate_focus_sessions(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        records: Sequence[ActivityRecord],
    ) -> None:
        try:
            await self._focus_sessions.validate(
                db_session, account_id=account_id, records=records
            )
        except (
            FocusSessionNotFoundError,
            FocusSessionInvalidTimeError,
        ) as error:
            raise TerminalBatchError(type(error).__name__) from None

    async def _ensure_device_order(
        self, db_session: AsyncSession, adopted: list[ActivityRecord]
    ) -> None:
        neighbours = await self._records.find_device_neighbours(db_session, adopted)
        for record in adopted:
            previous, following = neighbours[record.event_id]
            if not record.is_in_device_order(previous=previous, following=following):
                raise TerminalBatchError("projection_time_regression")

    async def _rebuild_legacy_projection(
        self, db_session: AsyncSession, scope: _AccountScope, *, latest: ActivityRecord
    ) -> None:
        # The first receipt marks an atomic transition from received_at tie order.
        # Rebuild even for duplicate-only batches; an unchanged prefix does not
        # prove that later legacy ties already follow the new ordering.
        start = datetime.min.replace(tzinfo=UTC)
        projection = TimelineProjection()
        after = None
        while page := await self._records.list_record_page(
            db_session, scope.device_ids, start=start, after=after
        ):
            for record in page:
                projection.feed(record)
            after = observation_key(page[-1])
        existing = await self._segments.list_segment_range(
            db_session, scope.account_id, start=start
        )
        changed = await self._segments.replace_account_segments(
            db_session,
            account_id=scope.account_id,
            projected=projection.finish(scope.now),
            existing=existing,
            # Keep replacement from converging before every legacy tie is rebuilt.
            event_observed_at=latest.observed_at,
        )
        if changed is not None:
            record_event(db_session, changed)

    async def _project(
        self,
        db_session: AsyncSession,
        scope: _AccountScope,
        *,
        adopted: list[ActivityRecord],
        latest: ActivityRecord | None,
    ) -> None:
        ordered = sorted(adopted, key=observation_key)
        if latest is None or observation_key(ordered[0]) > observation_key(latest):
            last_segment = await self._segments.find_last_account_segment(
                db_session, scope.account_id
            )
            if last_segment is not None:
                await self._append(
                    db_session, scope, ordered=ordered, last_segment=last_segment
                )
                return
        await self._replay(db_session, scope, ordered=ordered)

    async def _append(
        self,
        db_session: AsyncSession,
        scope: _AccountScope,
        *,
        ordered: list[ActivityRecord],
        last_segment: ActivityTimelineSegment,
    ) -> None:
        projection = TimelineProjection(segment_seed(last_segment))
        for record in ordered:
            projection.feed(record)
        changed = await self._segments.replace_account_segments(
            db_session,
            account_id=scope.account_id,
            projected=projection.finish(scope.now),
            existing=[last_segment],
            event_observed_at=ordered[-1].observed_at,
        )
        if changed is not None:
            record_event(db_session, changed)

    async def _replay(
        self,
        db_session: AsyncSession,
        scope: _AccountScope,
        *,
        ordered: list[ActivityRecord],
    ) -> None:
        observed_at = ordered[-1].observed_at
        start = await self._segments.find_replay_start(
            db_session, scope.account_id, observed_at=ordered[0].observed_at
        )
        projection = TimelineProjection()
        after = None
        remaining = {r.event_id for r in ordered}
        convergence = None
        while convergence is None and (
            page := await self._records.list_record_page(
                db_session, scope.device_ids, start=start, after=after
            )
        ):
            for record in page:
                remaining.discard(record.event_id)
                closed = projection.feed(record)
                if closed is not None and not remaining:
                    convergence = await self._converged_segment(
                        db_session,
                        account_id=scope.account_id,
                        closed=closed,
                        observed_at=observed_at,
                    )
                    if convergence is not None:
                        break
            after = observation_key(page[-1])
        existing = await self._segments.list_segment_range(
            db_session,
            scope.account_id,
            start=start,
            through=convergence.started_at if convergence else None,
        )
        projected = (
            projection.segments[:-1] if convergence else projection.finish(scope.now)
        )
        changed = await self._segments.replace_account_segments(
            db_session,
            account_id=scope.account_id,
            projected=projected,
            existing=existing,
            event_observed_at=observed_at,
        )
        if changed is not None:
            record_event(db_session, changed)

    async def _converged_segment(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        closed: ProjectedSegment,
        observed_at: datetime,
    ) -> ActivityTimelineSegment | None:
        old = await self._segments.find_account_segment_by_first_event(
            db_session, account_id=account_id, first_event_id=closed.first_event_id
        )
        if (
            old is None
            or closed.converged_index([old], observed_at=observed_at) is None
        ):
            return None
        return old


def _unique_keys(record: ActivityRecord) -> tuple[UUID, int]:
    """The keys that identify a record of one device's batch."""
    return record.event_id, record.sequence


def _conflict_status(record: ActivityRecord, stored: ActivityRecord) -> str:
    """Result of a record whose event ID or device sequence is already stored."""
    if stored.event_id != record.event_id:
        return "sequence_rejected"
    if stored.device_id == record.device_id:
        return "duplicate"
    return "event_id_rejected"


class ProcessActivityBatch(UseCase):
    """Consumer path: one transaction per delivered batch message (ADR 0006, 0007)."""

    def __init__(
        self, *, devices: DeviceDirectory, dispatcher: EventDispatcher, clock: Clock
    ) -> None:
        self._processor = ActivityBatchProcessor(clock=clock, devices=devices)
        self._dispatcher = dispatcher
        self._segments = TimelineSegmentRepository()

    async def execute(
        self, db_session: AsyncSession, *, account_id: UUID, batch: ActivityBatch
    ) -> list[dict[str, str]]:
        """Process the batch once; a redelivery returns the stored results.

        Raises `ActivityTimelineBusyError` when the account timeline lock is not
        acquired in time and `TerminalBatchError` with a safe diagnostic code.
        """
        async with unit_of_work(db_session, self._dispatcher):
            # Take the account lock before any focus session row lock, in the
            # order every other writer of the account uses, so none can deadlock.
            # No client waits here, so the checks the legacy path runs first
            # stay inside the processor.
            await self._segments.lock_timeline(db_session, account_id)
            return await self._processor.process(
                db_session, account_id=account_id, batch=batch
            )


class ProcessLegacyActivityBatch(UseCase):
    """Direct path: rejects a batch before the account timeline lock it holds."""

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        devices: DeviceDirectory,
        dispatcher: EventDispatcher,
        clock: Clock,
        acceptance_clock: AcceptanceClock,
    ) -> None:
        self._processor = ActivityBatchProcessor(clock=clock, devices=devices)
        self._accounts = accounts
        self._devices = devices
        self._dispatcher = dispatcher
        self._acceptance_clock = acceptance_clock
        self._segments = TimelineSegmentRepository()

    async def execute(
        self, db_session: AsyncSession, *, account_id: UUID, batch: ActivityBatch
    ) -> list[dict[str, str]]:
        """Process the batch under the account timeline lock.

        Raises identity's `AccountNotFoundError` for a missing or deleted
        account and `ActivityRecordOutsideAcceptanceWindowError` before taking
        the lock, `ActivityTimelineBusyError` and `TerminalBatchError`.
        """
        window = self._acceptance_clock()
        async with unit_of_work(db_session, self._dispatcher):
            # A rejected batch must not wait for the timeline lock.
            await self._accounts.ensure_active(db_session, account_id)
            owned = await self._devices.find_owned(
                db_session, account_id=account_id, device_id=batch.device_id
            )
            if owned is None:
                raise TerminalBatchError("device_not_owned")
            window.ensure_includes(record.observed_at for record in batch.records)
            await self._segments.lock_timeline(db_session, account_id)
            return await self._processor.process(
                db_session, account_id=account_id, batch=batch
            )


class AcceptActivityBatch(UseCase):
    """Hands a batch of an owned device to delivery without processing it."""

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        devices: DeviceDirectory,
        acceptance_clock: AcceptanceClock,
    ) -> None:
        self._accounts = accounts
        self._devices = devices
        self._acceptance_clock = acceptance_clock

    async def execute[B](
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        summary: ActivityBatchSummary,
        batch: B,
        publisher: ActivityBatchPublisher[B] | None,
    ) -> None:
        """Raise identity's `AccountNotFoundError` for a missing or deleted
        account, `ActivityDeviceNotFoundError` for a device the account does not
        own, `ActivityRecordOutsideAcceptanceWindowError` when any record of
        `summary` was observed outside the acceptance window and delivery
        answers, and `ActivityDeliveryUnavailableError` when delivery does not
        answer such a batch or does not confirm the publication.
        """
        window = self._acceptance_clock()
        async with read_snapshot(db_session):
            await self._accounts.ensure_active(db_session, account_id)
            owned = await self._devices.find_owned(
                db_session, account_id=account_id, device_id=summary.device_id
            )
        if owned is None:
            raise ActivityDeviceNotFoundError
        if publisher is None:
            raise ActivityDeliveryUnavailableError
        try:
            window.ensure_includes(summary.observed_at)
        except ActivityRecordOutsideAcceptanceWindowError:
            # Clients discard records rejected as too old and keep them on an
            # unavailable delivery, so reject only while delivery answers.
            if not await publisher.is_reachable():
                raise ActivityDeliveryUnavailableError from None
            raise
        await publisher.publish(account_id, batch)

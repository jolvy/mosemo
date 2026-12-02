"""Observation test helpers: the old single-record service calls over the use cases."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.entrypoints.consumer.activity_batches import BatchProcessingExecutor
from mosemo.identity.bootstrap import create_device_directory
from mosemo.identity.public import AccountDirectory, DeviceDirectory
from mosemo.observation.application.activities import (
    GetObservationTimeline,
    RecordActivity,
)
from mosemo.observation.bootstrap import (
    create_observation_timeline,
    create_process_activity_batch,
)
from mosemo.observation.presentation.activities.mappers import (
    ActivityRecordMapper,
    timeline_segment_response,
)
from mosemo.observation.presentation.activities.schemas import (
    ActivityCreateResponse,
    ActivityRecord,
    TimelineSegmentResponse,
)
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher


class ActivityService:
    """Records one activity and reads the timeline through the observation use
    cases, mapping requests and results as the removed activity service did."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        devices: DeviceDirectory,
        accounts: AccountDirectory,
        clock: Clock,
    ) -> None:
        self._session = session
        self._record_activity = RecordActivity(
            accounts=accounts,
            devices=devices,
            dispatcher=EventDispatcher(),
            clock=clock,
        )
        self._get_timeline = GetObservationTimeline(
            timeline=create_observation_timeline(), accounts=accounts, clock=clock
        )

    async def create_activity(
        self, *, account_id: UUID, record: ActivityRecord
    ) -> ActivityCreateResponse:
        stored = await self._record_activity.execute(
            self._session,
            account_id=account_id,
            record=ActivityRecordMapper().to_entity(record),
        )
        return ActivityCreateResponse.from_record(stored)

    async def get_timeline(
        self, *, account_id: UUID, date: date
    ) -> list[TimelineSegmentResponse]:
        segments = await self._get_timeline.execute(
            self._session, account_id=account_id, day=date
        )
        return [timeline_segment_response(segment) for segment in segments]


def batch_executor(
    sessions: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    *,
    clock: Clock,
) -> BatchProcessingExecutor:
    """The Consumer's executor over the batch use case, as `run_consumer` builds it."""
    return BatchProcessingExecutor(
        sessions,
        process_batch=create_process_activity_batch(
            devices=create_device_directory(),
            dispatcher=EventDispatcher(),
            clock=clock,
        ),
    )


def activity_request():
    return {
        "batchId": str(uuid4()),
        "deviceId": str(uuid4()),
        "records": [
            {
                "eventId": str(uuid4()),
                "sequence": 3,
                "recordType": "activity_observation",
                "observedAt": "2026-09-14T00:00:00Z",
                "timezoneId": "Asia/Seoul",
                "utcOffsetMinutes": 540,
                "context": {"kind": "opaque"},
            }
        ],
    }


def record(sequence, seconds, *, context=None, event_id=None):
    observed = datetime(2026, 9, 14, tzinfo=UTC) + timedelta(seconds=seconds)
    return {
        "eventId": str(event_id or uuid4()),
        "sequence": sequence,
        "recordType": "activity_observation",
        "observedAt": observed.isoformat().replace("+00:00", "Z"),
        "timezoneId": "Asia/Seoul",
        "utcOffsetMinutes": 540,
        "context": context or {"kind": "opaque"},
    }


def batch(device, records, *, batch_id=None):
    return {
        "batchId": str(batch_id or uuid4()),
        "deviceId": str(device),
        "records": records,
    }

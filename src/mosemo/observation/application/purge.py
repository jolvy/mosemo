from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.public import DeviceDirectory
from mosemo.observation.infrastructure.activity_records import (
    ActivityRecordRepository,
)
from mosemo.observation.infrastructure.batch_receipts import BatchReceiptRepository
from mosemo.observation.infrastructure.focus_sessions import FocusSessionRepository
from mosemo.observation.infrastructure.timeline_segments import (
    TimelineSegmentRepository,
)


class ObservationPurger:
    """Deletes a deleted account's observation rows one batch of one table at a
    time inside the caller's transaction; the caller decides the order and
    repeats each method until it returns 0."""

    def __init__(
        self,
        *,
        devices: DeviceDirectory,
        segments: TimelineSegmentRepository,
        records: ActivityRecordRepository,
        focus_sessions: FocusSessionRepository,
        receipts: BatchReceiptRepository,
    ) -> None:
        self._devices = devices
        self._segments = segments
        self._records = records
        self._focus_sessions = focus_sessions
        self._receipts = receipts

    async def purge_timeline_segments(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` timeline segments; return how many."""
        return await self._segments.delete_account_rows(
            db_session, account_id, limit=batch_size
        )

    async def purge_activity_records(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` records of the account's devices (records
        have no account column); return how many. The device rows go last, so
        every batch finds the same devices."""
        device_ids = await self._devices.list_device_ids(db_session, account_id)
        return await self._records.delete_device_rows(
            db_session, device_ids, limit=batch_size
        )

    async def purge_focus_sessions(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` focus sessions with their pauses; return how
        many sessions."""
        return await self._focus_sessions.delete_account_rows(
            db_session, account_id, limit=batch_size
        )

    async def purge_batch_receipts(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` activity batch receipts; return how many."""
        return await self._receipts.delete_account_rows(
            db_session, account_id, limit=batch_size
        )

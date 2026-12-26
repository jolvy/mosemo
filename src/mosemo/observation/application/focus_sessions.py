import logging
from collections.abc import Sequence
from datetime import date
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.public import AccountDirectory, DeviceDirectory
from mosemo.labels.public import LabelCatalog
from mosemo.observation.application.acceptance import AcceptanceClock
from mosemo.observation.domain.activities import (
    ActivityDeviceNotFoundError,
    ActivityRecord,
)
from mosemo.observation.domain.focus_sessions import (
    FocusSession,
    FocusSessionCompletion,
    FocusSessionConflictError,
    FocusSessionInvalidTimeError,
    FocusSessionNotFoundError,
)
from mosemo.observation.infrastructure.activity_records import (
    ActivityRecordRepository,
)
from mosemo.observation.infrastructure.focus_sessions import FocusSessionRepository
from mosemo.observation.infrastructure.timeline_segments import (
    TimelineSegmentRepository,
)
from mosemo.platform.database.transactions import read_snapshot, unit_of_work
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.application.use_case import UseCase
from mosemo.shared.domain.timezones import timeline_date_window

logger = logging.getLogger(__name__)


class FocusSessionLabelNotAvailableError(Exception):
    pass


class FocusSessionLinks:
    """Checks the focus sessions that activity records link to.

    Runs inside the caller's transaction and locks each session `FOR UPDATE` once.
    """

    def __init__(self, *, focus_sessions: FocusSessionRepository) -> None:
        self._focus_sessions = focus_sessions

    async def validate(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        records: Sequence[ActivityRecord],
    ) -> None:
        """Raise `FocusSessionNotFoundError` or `FocusSessionInvalidTimeError`."""
        loaded: dict[UUID, FocusSession] = {}
        for record in records:
            session_id = record.focus_session_id
            if session_id is None:
                continue
            if session_id not in loaded:
                focus = await self._focus_sessions.find_owned(
                    db_session, account_id=account_id, focus_session_id=session_id
                )
                if focus is None:
                    raise FocusSessionNotFoundError
                loaded[session_id] = focus
            loaded[session_id].validate_activity(
                account_id=account_id,
                device_id=record.device_id,
                observed_at=record.observed_at,
            )


class StartFocusSession(UseCase):
    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        focus_sessions: FocusSessionRepository,
        devices: DeviceDirectory,
        dispatcher: EventDispatcher,
        acceptance_clock: AcceptanceClock,
    ) -> None:
        self._accounts = accounts
        self._focus_sessions = focus_sessions
        self._devices = devices
        self._dispatcher = dispatcher
        self._acceptance_clock = acceptance_clock

    async def execute(
        self, db_session: AsyncSession, focus_session: FocusSession
    ) -> FocusSession:
        """Start the session once; a retry with the same start returns it.

        Raises identity's `AccountNotFoundError` for a missing or deleted
        account, `ActivityDeviceNotFoundError` for a device the account does not
        own, `FocusSessionConflictError` for the same ID with another start and
        `FocusSessionInvalidTimeError` for a new session that starts outside the
        window. A stored session is returned without the window check.
        """
        window = self._acceptance_clock()
        async with unit_of_work(db_session, self._dispatcher):
            await self._accounts.ensure_active(db_session, focus_session.account_id)
            owned = await self._devices.find_owned(
                db_session,
                account_id=focus_session.account_id,
                device_id=focus_session.device_id,
            )
            if owned is None:
                raise ActivityDeviceNotFoundError
            if not focus_session.starts_within(window):
                # Check the request value before storing: a session outside the
                # window is never stored, so only a retry of a stored one passes.
                stored = await self._focus_sessions.find_owned(
                    db_session,
                    account_id=focus_session.account_id,
                    focus_session_id=focus_session.id,
                )
                if stored is None:
                    raise FocusSessionInvalidTimeError
                if not stored.has_same_start(focus_session):
                    raise FocusSessionConflictError
                return stored
            stored, created = await self._focus_sessions.get_or_create(
                db_session, focus_session
            )
            if not created and (
                stored.account_id != focus_session.account_id
                or not stored.has_same_start(focus_session)
            ):
                raise FocusSessionConflictError
        return stored


class CompleteFocusSession(UseCase):
    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        focus_sessions: FocusSessionRepository,
        labels: LabelCatalog,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._focus_sessions = focus_sessions
        self._activity_records = ActivityRecordRepository()
        self._segments = TimelineSegmentRepository()
        self._labels = labels
        self._dispatcher = dispatcher
        self._clock = clock

    async def execute(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        focus_session_id: UUID,
        completion: FocusSessionCompletion,
    ) -> FocusSession:
        """Record the completion once; an identical retry returns the session.

        Raises identity's `AccountNotFoundError` for a missing or deleted
        account, `FocusSessionNotFoundError`, `FocusSessionLabelNotAvailableError`,
        and the session's `FocusSessionConflictError`/`FocusSessionInvalidTimeError`.
        The first completion logs the work gap and the dropped zero-length pauses.
        Raises `ActivityTimelineBusyError` when the account timeline lock is not
        acquired in time.
        """
        now = self._clock()
        first_completion = False
        async with unit_of_work(db_session, self._dispatcher):
            # The analytics marking of the completion takes this lock anyway; take
            # it before the session row lock, in the order every activity
            # recording path (single, legacy and Consumer) uses, so none can
            # deadlock.
            await self._segments.lock_timeline(db_session, account_id)
            await self._accounts.ensure_active(db_session, account_id)
            stored = await self._focus_sessions.find_owned(
                db_session, account_id=account_id, focus_session_id=focus_session_id
            )
            if stored is None:
                raise FocusSessionNotFoundError
            if stored.ended_at is None and not await self._labels.is_active(
                db_session, account_id=account_id, label_id=completion.label_id
            ):
                raise FocusSessionLabelNotAvailableError
            last_observed_at = await self._activity_records.find_last_observed_at(
                db_session, focus_session_id
            )
            first_completion = stored.ended_at is None
            stored.complete(completion, now=now, last_observed_at=last_observed_at)
        if first_completion:
            logger.info(
                "focus session completed",
                extra={
                    "operation": "focus_session_complete",
                    "work_seconds_gap": stored.work_seconds_gap(),
                    # Normalization drops only zero-length pauses.
                    "dropped_zero_pauses": len(completion.pauses or ())
                    - len(stored.pauses),
                },
            )
        return stored


class ListCompletedFocusSessions(UseCase):
    def __init__(
        self,
        *,
        focus_sessions: FocusSessionRepository,
        accounts: AccountDirectory,
        clock: Clock,
    ) -> None:
        self._focus_sessions = focus_sessions
        self._accounts = accounts
        self._clock = clock

    async def execute(
        self, db_session: AsyncSession, *, account_id: UUID, day: date
    ) -> list[FocusSession]:
        """Completed sessions that started on the account's calendar day, newest first.

        Raises identity's `AccountNotFoundError` when the account does not exist.
        """
        now = self._clock()
        async with read_snapshot(db_session):
            timezone = await self._accounts.get_timezone(db_session, account_id)
            window = timeline_date_window(
                account_timezone=timezone, requested_date=day, now=now
            )
            if window is None:
                return []
            _, start, end = window
            return await self._focus_sessions.list_completed(
                db_session, account_id, start=start, end=end
            )

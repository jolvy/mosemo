"""Observation assembly for the assembly roots: mapping, object graph, routers."""

from fastapi import APIRouter

from mosemo.identity.public import AccountDirectory, DeviceDirectory
from mosemo.labels.public import LabelCatalog
from mosemo.observation.application.acceptance import AcceptanceClock
from mosemo.observation.application.activities import (
    GetObservationTimeline,
    RecordActivity,
)
from mosemo.observation.application.batches import (
    AcceptActivityBatch,
    ProcessActivityBatch,
    ProcessLegacyActivityBatch,
    TerminalBatchError,
)
from mosemo.observation.application.focus_session_log import FocusSessionLog
from mosemo.observation.application.focus_sessions import (
    CompleteFocusSession,
    ListCompletedFocusSessions,
    StartFocusSession,
)
from mosemo.observation.application.ports import (
    ActivityBatchPublisher,
    ActivityDeliveryUnavailableError,
)
from mosemo.observation.application.purge import ObservationPurger
from mosemo.observation.application.timeline import ObservationTimeline
from mosemo.observation.domain.activities import OutagePeriod
from mosemo.observation.infrastructure.activity_records import (
    ActivityRecordRepository,
)
from mosemo.observation.infrastructure.batch_receipts import BatchReceiptRepository
from mosemo.observation.infrastructure.focus_sessions import FocusSessionRepository
from mosemo.observation.infrastructure.tables import map_tables
from mosemo.observation.infrastructure.timeline_segments import (
    TimelineSegmentRepository,
)
from mosemo.observation.presentation.activities.router import (
    BatchPublisherProvider,
)
from mosemo.observation.presentation.activities.router import (
    create_router as create_activities_router,
)
from mosemo.observation.presentation.activities.schemas import ActivityBatchRequest
from mosemo.observation.presentation.error_docs import ERROR_DOCS
from mosemo.observation.presentation.focus_sessions.router import (
    create_router as create_focus_sessions_router,
)
from mosemo.observation.presentation.messages import ActivityRegistrationRequested
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher

__all__ = [
    "ERROR_DOCS",
    "ActivityBatchPublisher",
    "ActivityBatchRequest",
    "ActivityDeliveryUnavailableError",
    "ActivityRegistrationRequested",
    "Observation",
    "ObservationAcceptance",
    "OutagePeriod",
    "ProcessActivityBatch",
    "TerminalBatchError",
    "create_focus_session_log",
    "create_observation_purger",
    "create_observation_timeline",
    "create_process_activity_batch",
    "map_tables",
]


def create_observation_purger(*, devices: DeviceDirectory) -> ObservationPurger:
    """The device directory comes from the assembly root."""
    return ObservationPurger(
        devices=devices,
        segments=TimelineSegmentRepository(),
        records=ActivityRecordRepository(),
        focus_sessions=FocusSessionRepository(),
        receipts=BatchReceiptRepository(),
    )


def create_observation_timeline() -> ObservationTimeline:
    return ObservationTimeline(segments=TimelineSegmentRepository())


def create_focus_session_log() -> FocusSessionLog:
    return FocusSessionLog(focus_sessions=FocusSessionRepository())


def create_process_activity_batch(
    *, devices: DeviceDirectory, dispatcher: EventDispatcher, clock: Clock
) -> ProcessActivityBatch:
    """The Consumer path use case; the Consumer opens a session per message."""
    return ProcessActivityBatch(devices=devices, dispatcher=dispatcher, clock=clock)


class ObservationAcceptance:
    """The use cases that accept observed times, over one acceptance clock."""

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        devices: DeviceDirectory,
        dispatcher: EventDispatcher,
        clock: Clock,
        outage: OutagePeriod | None,
    ) -> None:
        acceptance_clock = AcceptanceClock(clock=clock, outage=outage)
        self.accept_activity_batch = AcceptActivityBatch(
            accounts=accounts, devices=devices, acceptance_clock=acceptance_clock
        )
        self.process_legacy_activity_batch = ProcessLegacyActivityBatch(
            accounts=accounts,
            devices=devices,
            dispatcher=dispatcher,
            clock=clock,
            acceptance_clock=acceptance_clock,
        )
        self.start_focus_session = StartFocusSession(
            accounts=accounts,
            focus_sessions=FocusSessionRepository(),
            devices=devices,
            dispatcher=dispatcher,
            acceptance_clock=acceptance_clock,
        )


class Observation:
    """Stateless observation objects built once when an assembly root starts."""

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        devices: DeviceDirectory,
        labels: LabelCatalog,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        focus_sessions = FocusSessionRepository()
        self.observation_timeline = create_observation_timeline()
        self.record_activity = RecordActivity(
            accounts=accounts, devices=devices, dispatcher=dispatcher, clock=clock
        )
        self.get_observation_timeline = GetObservationTimeline(
            timeline=self.observation_timeline, accounts=accounts, clock=clock
        )
        self.process_activity_batch = create_process_activity_batch(
            devices=devices, dispatcher=dispatcher, clock=clock
        )
        self.complete_focus_session = CompleteFocusSession(
            accounts=accounts,
            focus_sessions=focus_sessions,
            labels=labels,
            dispatcher=dispatcher,
            clock=clock,
        )
        self.list_completed_focus_sessions = ListCompletedFocusSessions(
            focus_sessions=focus_sessions, accounts=accounts, clock=clock
        )

    def activities_router(
        self,
        acceptance: ObservationAcceptance,
        *,
        get_batch_publisher: BatchPublisherProvider,
    ) -> APIRouter:
        return create_activities_router(
            accept_activity_batch=acceptance.accept_activity_batch,
            process_legacy_activity_batch=acceptance.process_legacy_activity_batch,
            get_observation_timeline=self.get_observation_timeline,
            get_batch_publisher=get_batch_publisher,
        )

    def focus_sessions_router(self, acceptance: ObservationAcceptance) -> APIRouter:
        return create_focus_sessions_router(
            start_focus_session=acceptance.start_focus_session,
            complete_focus_session=self.complete_focus_session,
            list_completed_focus_sessions=self.list_completed_focus_sessions,
        )

from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import pytest

from mosemo.observation.domain.activities import (
    MAX_OBSERVATION_GAP,
    AcceptanceWindow,
    ActivityRecord,
    ActivityRecordOutsideAcceptanceWindowError,
    OutagePeriod,
    RecordType,
)
from mosemo.observation.domain.timeline import (
    ActivityTimelineKind,
    ActivityTimelineSegment,
    SegmentType,
)
from mosemo.shared.domain.timezones import Timezone


def activity_segment(
    *,
    started_at: datetime,
    ended_at: datetime | None = None,
    last_observed_at: datetime | None = None,
    context_kind: str = "detailed",
) -> ActivityTimelineSegment:
    return ActivityTimelineSegment(
        account_id=uuid4(),
        segment_type=SegmentType.ACTIVITY,
        started_at=started_at,
        ended_at=ended_at,
        first_event_id=uuid4(),
        first_device_id=uuid4(),
        first_sequence=0,
        last_event_id=uuid4(),
        last_observed_at=last_observed_at or ended_at or started_at,
        context={"kind": context_kind},
    )


@pytest.mark.parametrize(
    ("context_kind", "open_kind", "closed_kind"),
    [
        (
            "detailed",
            ActivityTimelineKind.IN_PROGRESS_ACTIVITY,
            ActivityTimelineKind.CLOSED_DETAILED_ACTIVITY,
        ),
        (
            "opaque",
            ActivityTimelineKind.OPAQUE_ACTIVITY,
            ActivityTimelineKind.OPAQUE_ACTIVITY,
        ),
    ],
)
def test_activity_segment_ends_only_after_in_progress_window(
    context_kind: str,
    open_kind: ActivityTimelineKind,
    closed_kind: ActivityTimelineKind,
) -> None:
    observed_at = datetime(2026, 9, 14, tzinfo=UTC)
    segment = activity_segment(
        started_at=observed_at,
        last_observed_at=observed_at,
        context_kind=context_kind,
    )

    for silence in (
        timedelta(seconds=60),
        timedelta(seconds=60, microseconds=1),
        timedelta(seconds=120),
    ):
        assert segment.effective_ended_at(observed_at + silence) is None
        assert segment.timeline_kind_at(observed_at + silence) is open_kind

    after = observed_at + timedelta(seconds=120, microseconds=1)
    assert segment.effective_ended_at(after) == observed_at
    assert segment.timeline_kind_at(after) is closed_kind
    assert segment.ended_at is None


def test_timeline_kind_distinguishes_gap_opaque_open_and_closed() -> None:
    observed_at = datetime(2026, 9, 14, tzinfo=UTC)
    now = observed_at + MAX_OBSERVATION_GAP + timedelta(seconds=1)
    open_detailed = activity_segment(
        started_at=observed_at,
        last_observed_at=observed_at,
    )
    closed_detailed = activity_segment(
        started_at=observed_at,
        ended_at=observed_at + timedelta(minutes=1),
    )
    opaque = activity_segment(
        started_at=observed_at,
        last_observed_at=observed_at,
        context_kind="opaque",
    )
    gap = ActivityTimelineSegment(
        account_id=uuid4(),
        segment_type=SegmentType.CAPTURE_GAP,
        started_at=observed_at,
        ended_at=None,
        first_event_id=uuid4(),
        first_device_id=uuid4(),
        first_sequence=0,
        last_event_id=None,
        last_observed_at=None,
        context=None,
        reason="screen_locked",
    )

    assert open_detailed.timeline_kind_at(observed_at) is (
        ActivityTimelineKind.IN_PROGRESS_ACTIVITY
    )
    assert closed_detailed.timeline_kind_at(now) is (
        ActivityTimelineKind.CLOSED_DETAILED_ACTIVITY
    )
    assert opaque.timeline_kind_at(now) is ActivityTimelineKind.OPAQUE_ACTIVITY
    assert gap.timeline_kind_at(now) is ActivityTimelineKind.CAPTURE_GAP


def test_timeline_kind_rejects_unknown_context_kind() -> None:
    observed_at = datetime(2026, 9, 14, tzinfo=UTC)
    segment = activity_segment(started_at=observed_at, context_kind="unknown")

    with pytest.raises(ValueError, match="unsupported activity context kind"):
        segment.timeline_kind_at(observed_at)


def test_overlaps_window_handles_boundaries_and_zero_duration() -> None:
    start = datetime(2026, 9, 14, tzinfo=UTC)
    end = start + timedelta(days=1)
    now = end + timedelta(days=1)
    at_start = activity_segment(started_at=start, ended_at=start)
    at_end = activity_segment(started_at=end, ended_at=end)
    ends_at_start = activity_segment(
        started_at=start - timedelta(minutes=1),
        ended_at=start,
    )
    overlaps_start = activity_segment(
        started_at=start - timedelta(minutes=1),
        ended_at=start + timedelta(microseconds=1),
    )
    open_at_start = activity_segment(
        started_at=start - timedelta(minutes=1),
        last_observed_at=start,
    )

    assert at_start.overlaps_window(start=start, end=end, now=now)
    assert not at_end.overlaps_window(start=start, end=end, now=now)
    assert not ends_at_start.overlaps_window(start=start, end=end, now=now)
    assert overlaps_start.overlaps_window(start=start, end=end, now=now)
    assert open_at_start.overlaps_window(start=start, end=end, now=start)


OBSERVED_AT = datetime(2026, 9, 14, tzinfo=UTC)
EVENT_ID = uuid4()
DEVICE_ID = uuid4()


def activity_record(**changes: object) -> ActivityRecord:
    received_at: Any = changes.pop("received_at", OBSERVED_AT)
    values: dict[str, Any] = {
        "event_id": EVENT_ID,
        "device_id": DEVICE_ID,
        "focus_session_id": None,
        "sequence": 3,
        "record_type": RecordType.ACTIVITY_OBSERVATION,
        "observed_at": OBSERVED_AT,
        "timezone_id": Timezone.ASIA_SEOUL,
        "utc_offset_minutes": 540,
        "payload": {"context": {"kind": "opaque"}},
        **changes,
    }
    record = ActivityRecord(**values)
    record.received_at = received_at
    return record


@pytest.mark.parametrize(
    ("field", "different_value"),
    [
        ("event_id", uuid4()),
        ("device_id", uuid4()),
        ("focus_session_id", uuid4()),
        ("sequence", 99),
        ("record_type", RecordType.COLLECTION_STATE_CHANGED),
        ("observed_at", OBSERVED_AT + timedelta(hours=2)),
        ("timezone_id", Timezone.UTC),
        ("utc_offset_minutes", 0),
        ("payload", {"context": {"kind": "opaque", "unexpected": True}}),
    ],
)
def test_has_same_content_compares_every_stored_request_field(
    field: str, different_value: object
) -> None:
    assert not activity_record().has_same_content(
        activity_record(**{field: different_value})
    )


def test_has_same_content_ignores_received_at() -> None:
    assert activity_record().has_same_content(
        activity_record(received_at=OBSERVED_AT + timedelta(days=1))
    )


@pytest.mark.parametrize(
    ("previous", "following", "expected"),
    [
        (None, None, True),
        (OBSERVED_AT, OBSERVED_AT, True),
        (OBSERVED_AT - timedelta(seconds=1), OBSERVED_AT + timedelta(seconds=1), True),
        (OBSERVED_AT + timedelta(microseconds=1), None, False),
        (None, OBSERVED_AT - timedelta(microseconds=1), False),
    ],
    ids=["no-neighbors", "same-time", "ordered", "before-previous", "after-next"],
)
def test_is_in_device_order_rejects_only_neighbor_regression(
    previous: datetime | None, following: datetime | None, *, expected: bool
) -> None:
    assert (
        activity_record().is_in_device_order(previous=previous, following=following)
        is expected
    )


ACCEPTED_AT = datetime(2026, 11, 20, 15, tzinfo=UTC)
SEOUL = timezone(timedelta(hours=9))
NEW_YORK = timezone(timedelta(hours=-5))


def acceptance_window(
    *, accepted_at: datetime = ACCEPTED_AT, outage: OutagePeriod | None = None
) -> AcceptanceWindow:
    return AcceptanceWindow(accepted_at=accepted_at, outage=outage)


@pytest.mark.parametrize(
    ("observed_at", "within"),
    [
        (datetime(2026, 11, 19, 15, tzinfo=UTC), True),
        (datetime(2026, 11, 20, 15, tzinfo=UTC), True),
        (datetime(2026, 11, 19, 14, 59, 59, 999000, tzinfo=UTC), False),
        (datetime(2026, 11, 20, 15, 0, 0, 1000, tzinfo=UTC), False),
    ],
    ids=["24_hours_before", "same_instant", "just_over_24_hours", "just_after"],
)
def test_acceptance_window_includes_both_ends_only(
    observed_at: datetime, *, within: bool
) -> None:
    assert acceptance_window().includes(observed_at) is within
    for zone in (SEOUL, NEW_YORK):
        assert acceptance_window().includes(observed_at.astimezone(zone)) is within
        assert (
            acceptance_window(accepted_at=ACCEPTED_AT.astimezone(zone)).includes(
                observed_at
            )
            is within
        )


def test_acceptance_window_check_names_every_outside_record_in_order() -> None:
    observed_at = [
        datetime(2026, 11, 20, 15, 0, 0, 1000, tzinfo=UTC),
        datetime(2026, 11, 20, 14, tzinfo=UTC),
        datetime(2026, 11, 19, 14, 59, 59, 999000, tzinfo=UTC),
    ]

    with pytest.raises(ActivityRecordOutsideAcceptanceWindowError) as raised:
        acceptance_window().ensure_includes(observed_at)

    assert raised.value.indexes == (0, 2)


def test_acceptance_window_check_passes_records_inside() -> None:
    acceptance_window().ensure_includes(
        [datetime(2026, 11, 19, 15, tzinfo=UTC), ACCEPTED_AT.astimezone(SEOUL)]
    )


# Ended long before the last 24 hours of `ACCEPTED_AT`.
OUTAGE = OutagePeriod(
    start=datetime(2026, 11, 15, tzinfo=UTC), end=datetime(2026, 11, 18, tzinfo=UTC)
)
MICROSECOND = timedelta(microseconds=1)


@pytest.mark.parametrize(
    ("observed_at", "within"),
    [
        pytest.param(OUTAGE.start, True, id="outage-start"),
        pytest.param(OUTAGE.end, True, id="outage-end"),
        pytest.param(OUTAGE.start - MICROSECOND, False, id="before-outage"),
        pytest.param(OUTAGE.end + MICROSECOND, False, id="after-outage"),
        pytest.param(ACCEPTED_AT - timedelta(hours=24), True, id="24-hours-before"),
        pytest.param(ACCEPTED_AT, True, id="same-instant"),
        pytest.param(ACCEPTED_AT + MICROSECOND, False, id="future"),
    ],
)
def test_outage_period_extends_the_acceptance_window(
    observed_at: datetime, *, within: bool
) -> None:
    window = acceptance_window(outage=OUTAGE)

    assert window.includes(observed_at) is within
    for zone in (SEOUL, NEW_YORK):
        assert window.includes(observed_at.astimezone(zone)) is within


def test_outage_period_does_not_accept_a_future_observation_inside_it() -> None:
    still_open = OutagePeriod(start=OUTAGE.start, end=ACCEPTED_AT + timedelta(days=1))
    window = acceptance_window(outage=still_open)

    assert window.includes(ACCEPTED_AT)
    assert not window.includes(ACCEPTED_AT + MICROSECOND)


def test_outage_period_rejects_a_start_after_its_end() -> None:
    OutagePeriod(start=OUTAGE.start, end=OUTAGE.start)
    with pytest.raises(ValueError, match="must not be after"):
        OutagePeriod(start=OUTAGE.start + MICROSECOND, end=OUTAGE.start)

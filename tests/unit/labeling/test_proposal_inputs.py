"""The app or site of an activity (R2) and its preceding activities (R10)."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from mosemo.labeling.application.proposals import (
    app_or_site,
    nearest_preceding_activities,
    summarize_context,
)
from mosemo.labeling.domain.suggestions import PrecedingActivity
from mosemo.observation.public import ActivityTimelineKind, ObservedSegment

ABSENT: dict[str, object] = {"status": "absent"}
T = datetime(2026, 9, 14, tzinfo=UTC)


def context(
    *,
    bundle_id: str | None = None,
    name: str | None = None,
    title: str | None = None,
    url: str | None = None,
) -> dict[str, object]:
    def captured(value: str | None) -> dict[str, object]:
        return ABSENT if value is None else {"status": "captured", "value": value}

    return {
        "kind": "detailed",
        "app": {"bundleId": captured(bundle_id), "name": captured(name)},
        "window": (
            ABSENT
            if title is None
            else {"status": "captured", "title": captured(title)}
        ),
        "web": (
            {"kind": "not_applicable"}
            if url is None
            else {"kind": "browser", "tabTitle": ABSENT, "url": captured(url)}
        ),
    }


def test_app_or_site_is_the_web_host_when_there_is_one() -> None:
    browsing = context(
        bundle_id="com.example.browser", url="https://docs.example.com/a?b=1"
    )

    assert app_or_site(browsing) == "docs.example.com"
    assert "web_host: docs.example.com" in summarize_context(browsing)


def test_app_or_site_is_the_bundle_id_without_a_web_host() -> None:
    assert app_or_site(context(bundle_id="com.example.editor", name="Editor")) == (
        "com.example.editor"
    )
    assert app_or_site(context(bundle_id="com.example.browser", url="not a url")) == (
        "com.example.browser"
    )


def test_app_or_site_is_none_without_web_host_or_bundle_id() -> None:
    assert app_or_site(context(name="Editor", title="notes")) is None


def segment(
    minute: int, kind: ActivityTimelineKind, item: dict[str, object] | None
) -> ObservedSegment:
    started_at = T + timedelta(minutes=minute)
    return ObservedSegment(
        id=uuid4(),
        account_id=uuid4(),
        first_event_id=uuid4(),
        started_at=started_at,
        last_observed_at=started_at,
        reason=None,
        context=item,
        ended_at=started_at + timedelta(seconds=30),
        kind=kind,
        version="v",
    )


def test_preceding_activities_are_the_nearest_four_closed_detailed_oldest_first() -> (
    None
):
    closed = ActivityTimelineKind.CLOSED_DETAILED_ACTIVITY
    latest_first = [
        segment(9, closed, context(name="A9", title="t9")),
        segment(8, ActivityTimelineKind.OPAQUE_ACTIVITY, {"kind": "opaque"}),
        segment(7, closed, context(name="A7")),
        segment(6, ActivityTimelineKind.CAPTURE_GAP, None),
        segment(5, closed, context(title="t5")),
        segment(4, closed, context(name="A4", title="t4")),
        segment(3, closed, context(name="A3", title="t3")),
    ]

    assert nearest_preceding_activities(latest_first) == (
        PrecedingActivity("A4", "t4"),
        PrecedingActivity(None, "t5"),
        PrecedingActivity("A7", None),
        PrecedingActivity("A9", "t9"),
    )


def test_no_closed_detailed_segment_means_no_preceding_activities() -> None:
    assert (
        nearest_preceding_activities(
            [segment(1, ActivityTimelineKind.CAPTURE_GAP, None)]
        )
        == ()
    )

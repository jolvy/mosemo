"""Period aggregates: elapsed bins, returns, per-axis counts and day sums."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from mosemo.analytics.domain.daily_stats import (
    AppUsage,
    AuxiliaryValues,
    DailyStats,
    SessionTotals,
    TargetUsage,
    UsageTime,
)
from mosemo.analytics.domain.period_insights import (
    AnalyzedSession,
    ElapsedBin,
    NamedTarget,
    Period,
    ReturnTotals,
    check_bin_minutes,
    elapsed_bins,
    lapse_context,
    lapse_pattern,
    period_transitions,
    period_usage,
    return_totals,
)
from mosemo.analytics.domain.session_analysis import (
    Distraction,
    LapseEvidence,
    SessionAnalysis,
    TimeComposition,
)
from mosemo.analytics.domain.transitions import TargetTransition
from mosemo.analytics.domain.usage_targets import (
    UNKNOWN_APP,
    LapseTarget,
    UsageTarget,
    UsageTargetKind,
)

START = datetime(2026, 11, 3, tzinfo=UTC)
MINUTE_US = 60_000_000
EDITOR = UsageTarget(kind=UsageTargetKind.APP, key="com.example.editor")
YOUTUBE = UsageTarget(kind=UsageTargetKind.SITE, key="youtube.com")
IDN = UsageTarget(kind=UsageTargetKind.SITE, key="xn--3e0b707e.kr")


def lapse(
    minute: float,
    *,
    entry: LapseTarget = YOUTUBE,
    previous: LapseTarget | None = EDITOR,
    returned: bool = True,
    lapse_us: int = MINUTE_US,
    context: dict[str, Any] | None = None,
    previous_context: dict[str, Any] | None = None,
) -> LapseEvidence:
    start = START + timedelta(minutes=minute)
    return LapseEvidence(
        start=start,
        end=start + timedelta(microseconds=lapse_us),
        entry_segment_id=f"segment-{minute}",
        entry_target=entry,
        entry_label_id="leisure",
        entry_context=context,
        previous_focus_target=previous,
        previous_focus_context=previous_context,
        previous_focus_label_id="coding" if previous else None,
        elapsed_us=int(minute * MINUTE_US),
        lapse_us=lapse_us,
        transitions=0,
        returned=returned,
    )


def analysis(
    *lapses: LapseEvidence,
    distractions: tuple[Distraction, ...] = (),
    app_names: dict[str, str] | None = None,
    focus_us: int = 0,
) -> SessionAnalysis:
    return SessionAnalysis(
        has_pause_info=True,
        analysis_us=focus_us + sum(row.lapse_us for row in lapses),
        target_transitions=(),
        composition=TimeComposition(
            focus_us=focus_us,
            lapse_us=sum(row.lapse_us for row in lapses),
            lapse_count=len(lapses),
        ),
        distractions=distractions,
        lapses=lapses,
        label_transitions=(),
        app_names=app_names or {},
    )


def counts(bins: tuple[ElapsedBin, ...]) -> dict[tuple[int, int | None], int]:
    return {(row.from_minutes, row.to_minutes): row.count for row in bins}


def test_ten_minute_bins_are_seven_with_empty_ones() -> None:
    """AC-9005, AC-9108: 4·22·27 minutes in 10-minute bins."""
    result = elapsed_bins(
        [4 * MINUTE_US, 22 * MINUTE_US, 27 * MINUTE_US], bin_minutes=10
    )
    assert result.bin_minutes == 10
    assert counts(result.bins) == {
        (0, 10): 1,
        (10, 20): 0,
        (20, 30): 2,
        (30, 40): 0,
        (40, 50): 0,
        (50, 60): 0,
        (60, None): 0,
    }


def test_five_minute_bins_split_the_same_lapses() -> None:
    """AC-9005: 0~5, 20~25 and 25~30 hold one lapse each."""
    result = elapsed_bins(
        [4 * MINUTE_US, 22 * MINUTE_US, 27 * MINUTE_US], bin_minutes=5
    )
    assert len(result.bins) == 13
    assert {key: n for key, n in counts(result.bins).items() if n} == {
        (0, 5): 1,
        (20, 25): 1,
        (25, 30): 1,
    }


def test_bins_include_their_start_and_exclude_their_end() -> None:
    """AC-9024: 60, 65 and 130 minutes are after 60 minutes; 10 minutes starts
    the second bin."""
    result = elapsed_bins(
        [0, 10 * MINUTE_US - 1, 10 * MINUTE_US, 60 * MINUTE_US - 1]
        + [60 * MINUTE_US, 65 * MINUTE_US, 130 * MINUTE_US],
        bin_minutes=10,
    )
    assert counts(result.bins) == {
        (0, 10): 2,
        (10, 20): 1,
        (20, 30): 0,
        (30, 40): 0,
        (40, 50): 0,
        (50, 60): 1,
        (60, None): 3,
    }


@pytest.mark.parametrize("bin_minutes", [1, 5, 10, 15, 30, 60])
def test_divisors_of_sixty_are_accepted(bin_minutes: int) -> None:
    check_bin_minutes(bin_minutes)
    assert len(elapsed_bins([], bin_minutes=bin_minutes).bins) == 60 // bin_minutes + 1


@pytest.mark.parametrize("bin_minutes", [0, -10, 7, 45, 120, True])
def test_other_widths_are_rejected(bin_minutes: int) -> None:
    with pytest.raises(ValueError, match="bin_minutes"):
        check_bin_minutes(bin_minutes)


def test_returns_split_returned_and_unreturned_lapses() -> None:
    """A zero-second lapse counts; the unreturned one keeps its lapse time."""
    result = return_totals(
        [
            lapse(1, lapse_us=0),
            lapse(2, lapse_us=3 * MINUTE_US),
            lapse(3, returned=False, lapse_us=5 * MINUTE_US),
        ]
    )
    assert result == ReturnTotals(
        returned_count=2,
        returned_lapse_us=3 * MINUTE_US,
        unreturned_count=1,
        unreturned_lapse_us=5 * MINUTE_US,
    )


def test_lapse_pattern_axes_each_sum_to_the_lapse_count() -> None:
    """AC-9108: three lapses over two sessions."""
    first = analysis(
        lapse(4, entry=YOUTUBE, previous=None),
        lapse(22, entry=UNKNOWN_APP, previous=EDITOR, returned=False),
        distractions=(
            Distraction(target=YOUTUBE, entries=1, lapse_us=MINUTE_US),
            Distraction(target=UNKNOWN_APP, entries=1, lapse_us=MINUTE_US),
        ),
        app_names={"com.example.editor": "Old Editor"},
        focus_us=10 * MINUTE_US,
    )
    second = analysis(
        lapse(27, entry=YOUTUBE, previous=EDITOR),
        distractions=(Distraction(target=YOUTUBE, entries=2, lapse_us=MINUTE_US),),
        app_names={"com.example.editor": "Editor"},
    )
    pattern = lapse_pattern([first, second], bin_minutes=10)

    assert pattern.session_count == 2
    assert pattern.composition == first.composition.plus(second.composition)
    assert pattern.composition.lapse_count == 3
    assert pattern.analysis_us == first.analysis_us + second.analysis_us
    for axis in (pattern.entry_targets, pattern.previous_focus_targets):
        assert sum(row.count for row in axis) == 3
    assert sum(row.count for row in pattern.elapsed.bins) == 3
    assert len(pattern.elapsed.bins) == 7
    assert pattern.returns.returned_count + pattern.returns.unreturned_count == 3
    youtube = NamedTarget(
        kind=UsageTargetKind.SITE, key="youtube.com", display_name="youtube.com"
    )
    editor = NamedTarget(
        kind=UsageTargetKind.APP, key="com.example.editor", display_name="Editor"
    )
    assert [(row.target, row.count) for row in pattern.entry_targets] == [
        (youtube, 2),
        (None, 1),
    ]
    assert [(row.target, row.count) for row in pattern.previous_focus_targets] == [
        (editor, 2),
        (None, 1),
    ]
    assert [
        (row.target, row.entries, row.lapse_us) for row in pattern.distractions
    ] == [(youtube, 3, 2 * MINUTE_US), (None, 1, MINUTE_US)]


def test_lapse_pattern_without_sessions_is_all_zero() -> None:
    pattern = lapse_pattern([], bin_minutes=15)
    assert pattern.session_count == 0
    assert pattern.analysis_us == 0
    assert pattern.composition == TimeComposition()
    assert pattern.entry_targets == ()
    assert pattern.previous_focus_targets == ()
    assert pattern.distractions == ()
    assert [row.count for row in pattern.elapsed.bins] == [0] * 5
    assert pattern.returns == ReturnTotals()


def browser(url: str | None, *, title: str | None) -> dict[str, Any]:
    tab = {"status": "captured", "value": title} if title else {"status": "absent"}
    return {
        "kind": "detailed",
        "app": {"bundleId": {"status": "captured", "value": "com.example.browser"}},
        "window": {"status": "captured", "title": tab}
        if title
        else {"status": "unavailable", "reason": "no access"},
        "web": {
            "kind": "browser",
            "tabTitle": tab,
            "url": {"status": "captured", "value": url}
            if url
            else {"status": "redacted", "reason": "private"},
        },
    }


def test_lapse_context_keeps_the_latest_in_ascending_order() -> None:
    sessions = [
        AnalyzedSession(id="a", analysis=analysis(lapse(1), lapse(5))),
        AnalyzedSession(
            id="b", analysis=analysis(lapse(3, entry=UNKNOWN_APP), lapse(9))
        ),
    ]
    items = lapse_context(sessions, entry_target=None, limit=3)
    assert [(item.focus_session_id, item.started_at.minute) for item in items] == [
        ("b", 3),
        ("a", 5),
        ("b", 9),
    ]
    only = lapse_context(sessions, entry_target="youtube.com", limit=50)
    assert [item.started_at.minute for item in only] == [1, 5, 9]
    unknown = lapse_context(sessions, entry_target="앱 미확인", limit=50)
    assert [item.entry.target for item in unknown] == [None]
    assert lapse_context(sessions, entry_target=None, limit=0) == ()
    for limit in (4, 5, 7):
        assert len(lapse_context(sessions, entry_target=None, limit=limit)) == 4
    with pytest.raises(ValueError, match="limit"):
        lapse_context(sessions, entry_target=None, limit=-1)


def test_lapse_context_drops_the_url_and_keeps_missing_values_none() -> None:
    entry = lapse(
        1,
        entry=IDN,
        previous=None,
        context=browser("https://www.Example.co.kr/watch?v=secret", title=None),
    )
    focused = lapse(
        2,
        context=browser(None, title="영상"),
        previous_context={
            "kind": "detailed",
            "window": {
                "status": "captured",
                "title": {"status": "captured", "value": "main.py"},
            },
            "web": {"kind": "not_applicable"},
        },
    )
    sessions = [AnalyzedSession(id="a", analysis=analysis(entry, focused))]
    first, second = lapse_context(sessions, entry_target=None, limit=50)

    assert first.previous_focus is None
    assert first.entry.target == NamedTarget(
        kind=UsageTargetKind.SITE, key=IDN.key, display_name="한국.kr"
    )
    assert first.entry.host == "www.example.co.kr"
    assert first.entry.window_title is None
    assert first.entry.tab_title is None
    assert first.entry.label_id == "leisure"
    assert "secret" not in repr(first)
    assert second.entry.host is None
    assert second.entry.tab_title == "영상"
    assert second.previous_focus is not None
    assert second.previous_focus.window_title == "main.py"
    assert second.previous_focus.tab_title is None
    assert second.previous_focus.host is None
    assert second.previous_focus.label_id == "coding"


def stats(
    *,
    apps: dict[str, tuple[str, int]],
    targets: dict[UsageTarget, int],
    transitions: list[int],
    unknown_us: int = 1,
) -> DailyStats:
    empty = DailyStats.empty()
    return (
        DailyStats(
            usage=UsageTime(
                apps=tuple(
                    AppUsage(app=app, name=name, us=us)
                    for app, (name, us) in apps.items()
                ),
                targets=tuple(
                    TargetUsage(target=target, us=us) for target, us in targets.items()
                ),
                unknown_app_us=unknown_us,
                opaque_us=2,
                observed_us=10,
            ),
            target_transitions=tuple(
                TargetTransition(
                    at=START, previous=EDITOR, next=YOUTUBE, previous_dwell_us=dwell
                )
                for dwell in transitions
            ),
            label_transitions=(),
            sessions=SessionTotals(
                count=0, analysis_us=0, composition=TimeComposition(), distractions=()
            ),
            auxiliary=AuxiliaryValues(
                short_dwell_transition_count=0,
                browser_without_url_us=3,
                capture_gap_count=0,
                silence_count=0,
                pending_us=0,
            ),
        )
        if apps or targets or transitions
        else empty
    )


def test_period_usage_sums_days_with_the_latest_app_name() -> None:
    days = [
        stats(
            apps={"com.example.editor": ("Old Editor", 5), "b.app": ("B", 9)},
            targets={EDITOR: 5, YOUTUBE: 4},
            transitions=[1_000_000, 9_000_000],
        ),
        DailyStats.empty(),
        stats(
            apps={"com.example.editor": ("Editor", 5)},
            targets={EDITOR: 5},
            transitions=[4_999_999],
        ),
    ]
    usage = period_usage(days)
    assert [(row.app, row.name, row.us) for row in usage.apps] == [
        ("com.example.editor", "Editor", 10),
        ("b.app", "B", 9),
    ]
    assert [
        (row.target.key, row.target.display_name, row.us) for row in usage.targets
    ] == [
        ("com.example.editor", "Editor", 10),
        ("youtube.com", "youtube.com", 4),
    ]
    assert (usage.unknown_app_us, usage.opaque_us, usage.observed_us) == (2, 4, 20)
    assert usage.browser_without_url_us == 6
    transitions = period_transitions(days)
    assert (transitions.count, transitions.short_dwell_count) == (3, 2)


def test_period_includes_both_ends() -> None:
    period = Period(first=date(2026, 11, 3), last=date(2026, 11, 5))
    assert period.days() == [date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 5)]
    assert Period(first=date(2026, 11, 3), last=date(2026, 11, 3)).days() == [
        date(2026, 11, 3)
    ]
    with pytest.raises(ValueError, match="period"):
        Period(first=date(2026, 11, 4), last=date(2026, 11, 3))

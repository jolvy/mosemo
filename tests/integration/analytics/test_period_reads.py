"""Period aggregates against the read use cases they must agree with.

Lapse aggregates equal the sum of `GetFocusSessionAnalysis` over the same
sessions (AC-9003, TC-3); period usage and transitions equal the sum of
`GetDailyStats` over the same dates (AC-9006). Times are minutes from
2026-11-03 00:00 Seoul; the clock reads 11-10 00:00.
"""

import logging
from collections import Counter
from datetime import date
from typing import Any
from uuid import UUID

import pytest

from mosemo.analytics.application.reads import FocusSessionAnalysisView
from mosemo.analytics.domain.session_analysis import TimeComposition
from mosemo.analytics.public import (
    LapseContextItem,
    LapsePattern,
    Period,
    PeriodTransitions,
    PeriodUsage,
    SessionSelection,
    UsageTargetKind,
)
from mosemo.platform.database.transactions import consistent_snapshot
from tests.support.analytics_batch import BatchWorld
from tests.support.analytics_sources import OPAQUE, SourceSeed, detailed

pytestmark = pytest.mark.asyncio

EDITOR = detailed("com.example.editor", name="Editor")
NOTES = detailed("com.example.notes", name="Notes")
SECRET_URL = "https://www.youtube.com/watch?v=secret-query"
VIDEO = detailed(
    "com.google.Chrome", name="Chrome", url=SECRET_URL, title="고양이 영상"
)
TUTORIAL = detailed(
    "com.google.Chrome",
    name="Chrome",
    url="https://www.youtube.com/private/path?list=tutorial",
    title="파이썬 강의",
)
PERIOD = Period(first=date(2026, 11, 3), last=date(2026, 11, 5))
DAY = 1440


def untitled_browser() -> dict[str, Any]:
    """A YouTube tab whose window and tab titles were not collected."""
    context = detailed("com.google.Chrome", name="Chrome", url="https://youtube.com/")
    context["window"] = {"status": "unavailable", "reason": "no access"}
    context["web"]["tabTitle"] = {"status": "redacted", "reason": "private"}
    return context


async def seed_sessions(world: BatchWorld) -> tuple[SourceSeed, dict[str, UUID]]:
    """Three sessions in the period and one after it:

    - 11-03 coding 0~60 with a pause 20~25: a zero-second lapse at 10, pending
      Notes 15~30, a returned lapse 30~40 and an unreturned one 50~60.
    - 11-04 leisure 0~40: Editor confirmed as coding lapses without return.
    - 11-05 coding 0~80: a lapse after 70 minutes and an opaque piece.
    - 11-06 coding: outside the period.
    """
    seed = await world.account()
    async with world.seeding(seed) as s:
        coding, leisure = s.coding, s.leisure
        s.confirm(s.activity(0, 10, EDITOR), coding)
        s.confirm(s.activity(10, 10, VIDEO), leisure)
        s.confirm(s.activity(10, 15, EDITOR), coding)
        s.activity(15, 30, NOTES)
        s.confirm(s.activity(30, 40, VIDEO), leisure)
        s.confirm(s.activity(40, 50, EDITOR), coding)
        s.confirm(s.activity(50, 60, VIDEO), leisure)
        first = s.focus(0, 60, label_id=coding, pauses=[(20, 25)])

        s.confirm(s.activity(DAY, DAY + 30, VIDEO), leisure)
        s.confirm(s.activity(DAY + 30, DAY + 40, EDITOR), coding)
        second = s.focus(DAY, DAY + 40, label_id=leisure, pauses=[])

        s.confirm(s.activity(2 * DAY, 2 * DAY + 70, EDITOR), coding)
        s.activity(2 * DAY + 70, 2 * DAY + 71, OPAQUE)
        s.confirm(s.activity(2 * DAY + 71, 2 * DAY + 75, NOTES), leisure)
        s.confirm(s.activity(2 * DAY + 75, 2 * DAY + 80, EDITOR), coding)
        third = s.focus(2 * DAY, 2 * DAY + 80, label_id=coding)

        s.confirm(s.activity(3 * DAY, 3 * DAY + 5, VIDEO), leisure)
        s.focus(3 * DAY, 3 * DAY + 10, label_id=coding)
    return seed, {"first": first.id, "second": second.id, "third": third.id}


async def session_analyses(
    world: BatchWorld, seed: SourceSeed, ids: list[UUID]
) -> list[FocusSessionAnalysisView]:
    views = []
    for focus_session_id in ids:
        async with world.factory() as session:
            views.append(
                await world.analytics.get_focus_session_analysis.execute(
                    session,
                    account_id=seed.account_id,
                    focus_session_id=focus_session_id,
                )
            )
    return views


async def read_pattern(
    world: BatchWorld,
    seed: SourceSeed,
    *,
    label_id: UUID | None,
    period: Period = PERIOD,
) -> LapsePattern:
    async with world.factory() as session, consistent_snapshot(session):
        return await world.analytics.period_lapses.lapse_pattern(
            session,
            seed.account_id,
            sessions=SessionSelection(period=period, label_id=label_id),
            bin_minutes=10,
        )


async def read_context(
    world: BatchWorld,
    seed: SourceSeed,
    *,
    period: Period = PERIOD,
    label_id: UUID | None = None,
    entry_target: str | None = None,
    limit: int = 50,
) -> tuple[LapseContextItem, ...]:
    async with world.factory() as session, consistent_snapshot(session):
        return await world.analytics.period_lapses.lapse_context(
            session,
            seed.account_id,
            sessions=SessionSelection(period=period, label_id=label_id),
            entry_target=entry_target,
            limit=limit,
        )


def assert_axes_sum_to_lapse_count(pattern: LapsePattern) -> None:
    lapse_count = pattern.composition.lapse_count
    assert sum(row.count for row in pattern.entry_targets) == lapse_count
    assert sum(row.count for row in pattern.previous_focus_targets) == lapse_count
    assert sum(row.count for row in pattern.elapsed.bins) == lapse_count
    returns = pattern.returns
    assert returns.returned_count + returns.unreturned_count == lapse_count


@pytest.mark.parametrize(
    ("label", "expected"),
    [("coding", ["first", "third"]), (None, ["first", "second", "third"])],
)
async def test_lapse_pattern_equals_the_sum_of_session_analyses(
    world: BatchWorld, label: str | None, expected: list[str]
) -> None:
    """AC-9003, TC-3."""
    seed, ids = await seed_sessions(world)
    label_id = seed.coding if label == "coding" else None
    pattern = await read_pattern(world, seed, label_id=label_id)
    views = await session_analyses(world, seed, [ids[name] for name in expected])

    composition = TimeComposition()
    distractions: Counter[tuple[str, str]] = Counter()
    lapses = []
    for view in views:
        analysis = view.analysis
        composition = composition.plus(analysis.composition)
        for row in analysis.distractions:
            distractions["entries", row.target.key] += row.entries
            distractions["lapse_us", row.target.key] += row.lapse_us
        lapses.extend(analysis.lapses)

    assert pattern.session_count == len(expected)
    assert pattern.analysis_us == sum(view.analysis.analysis_us for view in views)
    assert pattern.composition == composition
    assert composition.lapse_count == len(lapses) > 0
    assert composition.pending_us > 0
    got: Counter[tuple[str, str]] = Counter()
    for row in pattern.distractions:
        key = row.target.key if row.target else "앱 미확인"
        got["entries", key] += row.entries
        got["lapse_us", key] += row.lapse_us
    assert got == distractions
    assert_axes_sum_to_lapse_count(pattern)
    returns = pattern.returns
    assert returns.returned_lapse_us + returns.unreturned_lapse_us == sum(
        lapse.lapse_us for lapse in lapses
    )
    assert returns.unreturned_count == sum(not lapse.returned for lapse in lapses)
    after_hour = pattern.elapsed.bins[-1]
    assert after_hour.to_minutes is None
    assert after_hour.count == 1


async def test_period_without_completed_sessions_is_all_zero(
    world: BatchWorld,
) -> None:
    """AC-9009: no session started in the period; one in progress does not count."""
    seed, _ = await seed_sessions(world)
    async with world.seeding(seed) as s:
        s.focus(5 * DAY, None)
    empty = Period(first=date(2026, 11, 8), last=date(2026, 11, 9))
    pattern = await read_pattern(world, seed, label_id=None, period=empty)

    assert pattern.session_count == 0
    assert pattern.analysis_us == 0
    assert pattern.composition == TimeComposition()
    assert pattern.entry_targets == pattern.previous_focus_targets == ()
    assert pattern.distractions == ()
    assert len(pattern.elapsed.bins) == 7
    assert all(row.count == 0 for row in pattern.elapsed.bins)
    assert pattern.returns.returned_count == pattern.returns.unreturned_count == 0
    assert pattern.returns.returned_lapse_us == pattern.returns.unreturned_lapse_us == 0
    assert await read_context(world, seed, period=empty) == ()


async def test_lapse_context_shows_the_previous_focus_and_the_entry(
    world: BatchWorld,
) -> None:
    """AC-9004, AC-9109, AC-9015."""
    seed = await world.account()
    async with world.seeding(seed) as s:
        # Starts with a lapse on an untitled tab: no previous focus.
        s.confirm(s.activity(0, 5, untitled_browser()), s.leisure)
        s.confirm(s.activity(5, 20, TUTORIAL), s.coding)
        s.activity(20, 22, OPAQUE)
        s.confirm(s.activity(22, 30, VIDEO), s.leisure)
        first = s.focus(0, 30, label_id=s.coding)
        s.confirm(s.activity(DAY, DAY + 10, EDITOR), s.coding)
        s.confirm(s.activity(DAY + 10, DAY + 12, NOTES), s.leisure)
        s.focus(DAY, DAY + 20, label_id=s.coding)

    items = await read_context(world, seed, label_id=seed.coding)

    assert [item.started_at for item in items] == sorted(
        item.started_at for item in items
    )
    untitled, video, notes = items
    assert untitled.focus_session_id == video.focus_session_id == str(first.id)
    assert untitled.previous_focus is None
    assert untitled.entry.window_title is None
    assert untitled.entry.tab_title is None
    assert untitled.entry.host == "youtube.com"

    previous = video.previous_focus
    assert previous is not None
    assert previous.target is not None
    assert (previous.target.kind, previous.target.key) == (
        UsageTargetKind.SITE,
        "youtube.com",
    )
    assert previous.host == "www.youtube.com"
    assert previous.tab_title == previous.window_title == "파이썬 강의"
    assert previous.label_id == str(seed.coding)
    entry = video.entry
    assert entry.target == previous.target
    assert entry.tab_title == "고양이 영상"
    assert entry.label_id == str(seed.leisure)

    assert notes.previous_focus is not None
    assert notes.previous_focus.target is not None
    assert notes.previous_focus.target.display_name == "Editor"
    assert notes.entry.target is not None
    assert notes.entry.target.display_name == "Notes"
    assert notes.entry.host is None

    text = repr(items)
    for hidden in ("watch", "secret-query", "/private/path", "tutorial", "opaque"):
        assert hidden not in text

    latest = await read_context(world, seed, limit=2)
    assert latest == (video, notes)
    youtube = await read_context(world, seed, entry_target="youtube.com")
    assert youtube == (untitled, video)


async def test_lapse_pattern_has_no_url(world: BatchWorld) -> None:
    """AC-9015: the pattern names sites by their key only."""
    seed, _ = await seed_sessions(world)
    text = repr(await read_pattern(world, seed, label_id=None))
    assert "youtube.com" in text
    assert "watch" not in text
    assert "secret-query" not in text


def seed_day(seed: SourceSeed, day: int) -> None:
    """Editor → YouTube after three seconds → Notes → an opaque and an unknown app."""
    start = day * DAY + 60
    seed.activity(start, start + 0.05, EDITOR)
    seed.activity(start + 0.05, start + 10, VIDEO)
    seed.activity(start + 10, start + 20 + day, NOTES)
    seed.activity(start + 20 + day, start + 25 + day, OPAQUE)
    seed.activity(start + 25 + day, start + 30 + day, detailed(None))
    seed.activity(
        start + 30 + day,
        start + 35 + day,
        detailed("com.google.Chrome", name=f"Chrome {day}", url="about:blank"),
    )


async def read_period(
    world: BatchWorld, seed: SourceSeed
) -> tuple[PeriodUsage, PeriodTransitions]:
    async with world.factory() as session, consistent_snapshot(session):
        reader = world.analytics.period_stats
        usage = await reader.usage(session, seed.account_id, period=PERIOD)
        transitions = await reader.target_transitions(
            session, seed.account_id, period=PERIOD
        )
    return usage, transitions


async def test_period_usage_and_transitions_equal_the_daily_stats_sum(
    world: BatchWorld,
) -> None:
    """AC-9006: 11-03 stored, 11-04 stored then marked, 11-05 never stored."""
    seed = await world.account()
    async with world.seeding(seed) as s:
        for day in range(3):
            seed_day(s, day)
    await world.mark_days(seed, date(2026, 11, 3), date(2026, 11, 4))
    await world.run()
    # Without a marker 11-03 keeps its stored row: this later Editor half hour
    # must not reach the period sum.
    async with world.seeding(seed) as s:
        s.activity(600, 630, EDITOR)
    await world.write_source(
        seed,
        change=lambda s: s.activity(DAY + 200, DAY + 260, EDITOR),
        day=date(2026, 11, 4),
    )
    async with world.factory() as session:
        for day, stored in (
            (date(2026, 11, 3), True),
            (date(2026, 11, 4), True),
            (date(2026, 11, 5), False),
        ):
            row = await world.stats.find(
                session, account_id=seed.account_id, local_date=day
            )
            assert (row is not None) is stored
        assert await world.markers.find(
            session, account_id=seed.account_id, local_date=date(2026, 11, 4)
        )

    usage, transitions = await read_period(world, seed)
    daily = [(await world.read(seed.account_id, day)).stats for day in PERIOD.days()]

    apps: Counter[str] = Counter()
    targets: Counter[str] = Counter()
    for stats in daily:
        apps.update({row.app: row.us for row in stats.usage.apps})
        targets.update({row.target.key: row.us for row in stats.usage.targets})
    assert {row.app: row.us for row in usage.apps} == apps
    assert {row.target.key: row.us for row in usage.targets} == targets
    assert [row.us for row in usage.apps] == sorted(apps.values(), reverse=True)
    names = {row.app: row.name for row in usage.apps}
    assert names["com.google.Chrome"] == "Chrome 2"
    editor = next(
        row for row in usage.targets if row.target.key == "com.example.editor"
    )
    assert editor.target.display_name == "Editor"
    assert editor.us == apps["com.example.editor"]
    assert apps["com.example.editor"] > 3 * 3_000_000
    assert apps["com.example.editor"] < (3 * 3 + 60 * 60 + 1) * 1_000_000
    for field in ("unknown_app_us", "opaque_us", "observed_us"):
        assert getattr(usage, field) == sum(
            getattr(stats.usage, field) for stats in daily
        )
    assert usage.browser_without_url_us == sum(
        stats.auxiliary.browser_without_url_us for stats in daily
    )
    assert transitions.count == sum(len(stats.target_transitions) for stats in daily)
    assert transitions.short_dwell_count == 3
    assert transitions.count > transitions.short_dwell_count


async def test_period_reads_log_timings_without_content(
    world: BatchWorld, caplog: pytest.LogCaptureFixture
) -> None:
    """One line per aggregate with counts and milliseconds only (docs/logging.md)."""
    seed, _ = await seed_sessions(world)
    logger = logging.getLogger("mosemo.analytics.application.period_reads")
    saved = (logger.disabled, logger.propagate, logger.level)
    logger.disabled, logger.propagate = False, False
    logger.setLevel(logging.INFO)
    logger.addHandler(caplog.handler)
    try:
        await read_pattern(world, seed, label_id=None)
        await read_context(world, seed)
        await read_period(world, seed)
    finally:
        logger.removeHandler(caplog.handler)
        logger.disabled, logger.propagate = saved[:2]
        logger.setLevel(saved[2])

    records = [record for record in caplog.records if record.name == logger.name]
    assert [record.__dict__["operation"] for record in records] == [
        "analytics_lapse_pattern",
        "analytics_lapse_context",
        "analytics_period_usage",
        "analytics_period_transitions",
    ]
    fields = (
        "computed_count",
        "stored_count",
        "source_read_ms",
        "snapshot_build_ms",
        "compute_ms",
        "segment_count",
    )
    assert records[0].__dict__["computed_count"] == 3
    for record in records:
        assert record.getMessage() == "analytics period read"
        for name in fields:
            assert isinstance(record.__dict__[name], int | float)
        text = repr(record.__dict__)
        for hidden in (str(seed.account_id), "2026-11", "youtube", "영상"):
            assert hidden not in text

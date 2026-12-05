"""The activity lookup against the real analytics period aggregates.

Times are minutes from 2026-11-03 00:00 Seoul (a Tuesday); the clock reads
11-10 00:00 Seoul, so today is Tuesday 11-10 and the 90 query dates start on
08-13.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.application.activity_lookup import ActivityLookup, ActivityLookups
from mosemo.agent.domain.activity_queries import (
    LapseContextArguments,
    LapsePatternArguments,
    PeriodArgument,
    PeriodKind,
    QueryArgumentRejectedError,
    QueryLimitExceededError,
    TargetTransitionsArguments,
    UsageArguments,
)
from mosemo.agent.domain.evidence import (
    Evidence,
    EvidencePeriod,
    LapsePatternEvidence,
    evidence_from_json,
    evidence_to_json,
)
from mosemo.identity.bootstrap import create_account_directory
from tests.support.analytics_batch import BatchWorld
from tests.support.analytics_sources import OPAQUE, SourceSeed, at, detailed

pytestmark = pytest.mark.asyncio

DAY = 1440
EDITOR = detailed("com.example.editor", name="Editor")
SECRET_URL = "https://www.youtube.com/watch?v=secret-query"
VIDEO = detailed("com.google.Chrome", name="Chrome", url=SECRET_URL, title="영상")
OTHER_APP = detailed("com.example.other-account", name="Other Account App")
# An opaque activity carrying details it should not have: none may surface.
OPAQUE_WITH_DETAILS: dict[str, Any] = {
    **OPAQUE,
    "app": {"bundleId": {"status": "captured", "value": "com.secret.opaque"}},
    "window": {
        "status": "captured",
        "title": {"status": "captured", "value": "비밀 창"},
    },
    "web": {
        "kind": "browser",
        "url": {"status": "captured", "value": "https://opaque-host.example/x"},
    },
}
WEEK = PeriodArgument(
    kind=PeriodKind.CUSTOM, start=date(2026, 11, 3), end=date(2026, 11, 5)
)


def lookups(world: BatchWorld) -> ActivityLookups:
    return ActivityLookups(
        accounts=create_account_directory(),
        lapses=world.analytics.period_lapses,
        stats=world.analytics.period_stats,
        clock=world.clock,
    )


@asynccontextmanager
async def lookup_for(
    world: BatchWorld, seed: SourceSeed, *, query_limit: int = 12
) -> AsyncIterator[tuple[ActivityLookup, AsyncSession]]:
    async with world.factory() as session:
        yield (
            lookups(world).start(session, seed.account_id, query_limit=query_limit),
            session,
        )


async def seed_lapses(
    world: BatchWorld, *, lapses: int, start: float = DAY
) -> SourceSeed:
    """One coding session on 11-04 alternating ten-minute Editor (coding) and
    video (leisure) pieces: `lapses` focus lapses, no pending time."""
    seed = await world.account()
    async with world.seeding(seed) as s:
        for index in range(lapses):
            base = start + index * 20
            s.confirm(s.activity(base, base + 10, EDITOR), s.coding)
            s.confirm(s.activity(base + 10, base + 20, VIDEO), s.leisure)
        s.focus(start, start + lapses * 20, label_id=s.coding)
    return seed


async def test_five_lapses_without_pending_are_enough_evidence(
    world: BatchWorld,
) -> None:
    """AC-9008."""
    seed = await seed_lapses(world, lapses=5)
    async with lookup_for(world, seed) as (lookup, _):
        pattern = await lookup.lapse_pattern(LapsePatternArguments(period=WEEK))
    assert pattern.session_count == 1
    assert pattern.composition.lapse_count == 5
    assert pattern.composition.pending_us == 0
    assert not pattern.insufficient_evidence


async def test_four_lapses_are_insufficient_evidence(world: BatchWorld) -> None:
    """AC-9008."""
    seed = await seed_lapses(world, lapses=4)
    async with lookup_for(world, seed) as (lookup, _):
        pattern = await lookup.lapse_pattern(LapsePatternArguments(period=WEEK))
    assert pattern.composition.lapse_count == 4
    assert pattern.insufficient_evidence


async def test_pending_half_of_the_analysis_time_is_insufficient(
    world: BatchWorld,
) -> None:
    """AC-9009: five lapses in 100 minutes and 100 pending minutes after them."""
    seed = await world.account()
    async with world.seeding(seed) as s:
        for index in range(5):
            base = DAY + index * 20
            s.confirm(s.activity(base, base + 10, EDITOR), s.coding)
            s.confirm(s.activity(base + 10, base + 20, VIDEO), s.leisure)
        s.activity(DAY + 100, DAY + 200, EDITOR)
        s.focus(DAY, DAY + 200, label_id=s.coding)
    async with lookup_for(world, seed) as (lookup, _):
        pattern = await lookup.lapse_pattern(LapsePatternArguments(period=WEEK))
    composition = pattern.composition
    assert composition.lapse_count >= 5
    assert composition.pending_us * 2 >= composition.analysis_us > 0
    assert pattern.insufficient_evidence


async def test_no_completed_session_is_zero_and_insufficient(
    world: BatchWorld,
) -> None:
    """AC-9008, FR-13."""
    seed = await world.account()
    async with lookup_for(world, seed) as (lookup, _):
        pattern = await lookup.lapse_pattern(
            LapsePatternArguments(period=PeriodArgument(kind=PeriodKind.THIS_WEEK))
        )
    assert pattern.period == EvidencePeriod(
        first=date(2026, 11, 9), last=date(2026, 11, 10)
    )
    assert pattern.session_count == 0
    assert pattern.composition.lapse_count == 0
    assert pattern.composition.analysis_us == 0
    assert pattern.insufficient_evidence


async def test_only_the_last_90_dates_are_read(world: BatchWorld) -> None:
    """AC-9019: the evidence period is the part inside the 90 dates."""
    seed = await seed_lapses(world, lapses=5)
    period = PeriodArgument(
        kind=PeriodKind.CUSTOM, start=date(2026, 6, 1), end=date(2026, 11, 5)
    )
    async with lookup_for(world, seed) as (lookup, _):
        pattern = await lookup.lapse_pattern(LapsePatternArguments(period=period))
        usage = await lookup.usage(UsageArguments(period=period))
    inside = EvidencePeriod(first=date(2026, 8, 13), last=date(2026, 11, 5))
    assert pattern.period == inside
    assert usage.period == inside
    assert pattern.session_count == 1
    assert usage.observed_us > 0


async def test_a_period_wholly_before_the_90_dates_reads_nothing(
    world: BatchWorld,
) -> None:
    """AC-9019."""
    seed = await seed_lapses(world, lapses=5)
    period = PeriodArgument(
        kind=PeriodKind.CUSTOM, start=date(2026, 1, 1), end=date(2026, 8, 12)
    )
    async with lookup_for(world, seed) as (lookup, session):
        pattern = await lookup.lapse_pattern(
            LapsePatternArguments(period=period, bin_minutes=30)
        )
        context = await lookup.lapse_context(LapseContextArguments(period=period))
        usage = await lookup.usage(UsageArguments(period=period))
        transitions = await lookup.target_transitions(
            TargetTransitionsArguments(period=period)
        )
        assert not session.in_transaction()
    requested = EvidencePeriod(first=date(2026, 1, 1), last=date(2026, 8, 12))
    assert pattern == LapsePatternEvidence.empty(
        requested, label_id=None, bin_minutes=30
    )
    assert context.period == usage.period == transitions.period == requested
    assert context.items == ()
    assert usage.observed_us == 0
    assert usage.apps == ()
    assert transitions.count == 0
    assert len(lookup.evidence) == 4


async def test_bin_width_7_is_rejected_and_counted_but_not_evidence(
    world: BatchWorld,
) -> None:
    """AC-9024."""
    seed = await seed_lapses(world, lapses=5)
    async with lookup_for(world, seed) as (lookup, session):
        with pytest.raises(QueryArgumentRejectedError):
            await lookup.lapse_pattern(
                LapsePatternArguments(period=WEEK, bin_minutes=7)
            )
        assert lookup.query_count == 1
        assert lookup.evidence == ()
        pattern = await lookup.lapse_pattern(LapsePatternArguments(period=WEEK))
        assert not session.in_transaction()
    assert pattern.elapsed.bin_minutes == 10
    assert len(pattern.elapsed.bins) == 7
    assert lookup.query_count == 2
    assert lookup.evidence == (pattern,)


async def test_custom_period_without_dates_is_rejected(world: BatchWorld) -> None:
    seed = await world.account()
    async with lookup_for(world, seed) as (lookup, session):
        with pytest.raises(QueryArgumentRejectedError):
            await lookup.usage(
                UsageArguments(period=PeriodArgument(kind=PeriodKind.CUSTOM))
            )
        assert not session.in_transaction()
    assert lookup.query_count == 1
    assert lookup.evidence == ()


async def test_queries_in_turn_give_evidence_in_order_outside_a_transaction(
    world: BatchWorld,
) -> None:
    seed = await seed_lapses(world, lapses=5)
    async with lookup_for(world, seed) as (lookup, session):
        transitions = await lookup.target_transitions(
            TargetTransitionsArguments(period=WEEK)
        )
        assert not session.in_transaction()
        context = await lookup.lapse_context(LapseContextArguments(period=WEEK))
        assert not session.in_transaction()
    assert lookup.evidence == (transitions, context)
    assert transitions.count > 0
    assert len(context.items) == 5
    assert lookup.query_count == 2


async def test_a_query_over_the_limit_fails(world: BatchWorld) -> None:
    seed = await world.account()
    async with lookup_for(world, seed, query_limit=1) as (lookup, _):
        await lookup.usage(UsageArguments(period=WEEK))
        with pytest.raises(QueryLimitExceededError):
            await lookup.usage(UsageArguments(period=WEEK))
    assert len(lookup.evidence) == 1


async def test_lapse_context_filters_by_entry_target(world: BatchWorld) -> None:
    seed = await seed_lapses(world, lapses=5)
    async with lookup_for(world, seed) as (lookup, _):
        sites = await lookup.lapse_context(
            LapseContextArguments(period=WEEK, entry_target="youtube.com")
        )
        apps = await lookup.lapse_context(
            LapseContextArguments(period=WEEK, entry_target="com.example.editor")
        )
    assert len(sites.items) == 5
    assert sites.entry_target == "youtube.com"
    assert apps.items == ()


async def test_this_week_follows_the_account_date_around_midnight(
    world: BatchWorld,
) -> None:
    """AC-9025: Tuesday 23:59:59.999999 Seoul is still Tuesday; a microsecond
    later it is Wednesday and this week runs Monday to Wednesday."""
    seed = await world.account()
    this_week = UsageArguments(period=PeriodArgument(kind=PeriodKind.THIS_WEEK))
    monday = date(2026, 11, 9)
    world.clock.now = at(8 * DAY) - timedelta(microseconds=1)
    async with lookup_for(world, seed) as (lookup, _):
        before = await lookup.usage(this_week)
    world.clock.now = at(8 * DAY)
    async with lookup_for(world, seed) as (lookup, _):
        after = await lookup.usage(this_week)
    assert before.period == EvidencePeriod(first=monday, last=date(2026, 11, 10))
    assert after.period == EvidencePeriod(first=monday, last=date(2026, 11, 11))


async def all_evidence_json(world: BatchWorld, seed: SourceSeed) -> str:
    async with lookup_for(world, seed) as (lookup, _):
        await lookup.lapse_pattern(LapsePatternArguments(period=WEEK))
        await lookup.lapse_context(LapseContextArguments(period=WEEK))
        await lookup.usage(UsageArguments(period=WEEK))
        await lookup.target_transitions(TargetTransitionsArguments(period=WEEK))
    return json.dumps(
        [evidence_to_json(item) for item in lookup.evidence], ensure_ascii=False
    )


async def test_an_account_sees_only_its_own_activity(world: BatchWorld) -> None:
    mine = await seed_lapses(world, lapses=5)
    other = await world.account()
    async with world.seeding(other) as s:
        s.confirm(s.activity(DAY, DAY + 30, OTHER_APP), s.coding)
        s.confirm(s.activity(DAY + 30, DAY + 60, VIDEO), s.leisure)
        s.focus(DAY, DAY + 60, label_id=s.coding)
    text = await all_evidence_json(world, mine)
    assert "com.example.other-account" not in text
    assert "Other Account App" not in text
    assert str(other.account_id) not in text
    async with lookup_for(world, mine) as (lookup, _):
        usage = await lookup.usage(UsageArguments(period=WEEK))
    assert usage.observed_us == 100 * 60_000_000


async def test_evidence_has_no_url_path_or_opaque_details(world: BatchWorld) -> None:
    """AC-9015."""
    seed = await world.account()
    async with world.seeding(seed) as s:
        for index in range(5):
            base = DAY + index * 20
            s.confirm(s.activity(base, base + 10, EDITOR), s.coding)
            s.confirm(s.activity(base + 10, base + 19, VIDEO), s.leisure)
            s.activity(base + 19, base + 20, OPAQUE_WITH_DETAILS)
        s.focus(DAY, DAY + 100, label_id=s.coding)
    text = await all_evidence_json(world, seed)
    assert "www.youtube.com" in text
    assert "youtube.com/watch" not in text
    assert "/watch" not in text
    assert "secret-query" not in text
    assert "비밀 창" not in text
    assert "com.secret.opaque" not in text
    assert "opaque-host" not in text


async def test_evidence_reads_back_from_json_unchanged(world: BatchWorld) -> None:
    seed = await seed_lapses(world, lapses=5)
    async with lookup_for(world, seed) as (lookup, _):
        await lookup.lapse_pattern(
            LapsePatternArguments(period=WEEK, label_id=seed.coding, bin_minutes=5)
        )
        await lookup.lapse_context(LapseContextArguments(period=WEEK))
        await lookup.usage(UsageArguments(period=WEEK))
        await lookup.target_transitions(TargetTransitionsArguments(period=WEEK))
    stored = json.dumps([evidence_to_json(item) for item in lookup.evidence])
    assert tuple(evidence_from_json(item) for item in json.loads(stored)) == (
        lookup.evidence
    )


async def test_each_kept_result_is_told_in_order_and_a_rejected_one_is_not(
    world: BatchWorld,
) -> None:
    """The answer job is told each answer evidence as the query records it."""
    seed = await seed_lapses(world, lapses=5)
    told: list[Evidence] = []
    async with world.factory() as session:
        lookup = lookups(world).start(session, seed.account_id, on_evidence=told.append)
        usage = await lookup.usage(UsageArguments(period=WEEK))
        assert told == [usage]
        with pytest.raises(QueryArgumentRejectedError):
            await lookup.lapse_pattern(
                LapsePatternArguments(period=WEEK, bin_minutes=7)
            )
        transitions = await lookup.target_transitions(
            TargetTransitionsArguments(period=WEEK)
        )
    assert told == [usage, transitions]
    assert lookup.evidence == (usage, transitions)

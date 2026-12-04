"""TC-1: the loaded agent evaluation accounts give the intended activity query
results, read through `ActivityLookups` with the clock at noon of the
reference date (Friday 2026-11-27, Asia/Seoul)."""

import json
from collections.abc import Awaitable, Callable, Iterator
from datetime import date, datetime, timedelta
from types import ModuleType
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.application.activity_lookup import ActivityLookup, ActivityLookups
from mosemo.agent.domain.activity_queries import (
    LapseContextArguments,
    LapsePatternArguments,
    PeriodArgument,
    PeriodKind,
    TargetTransitionsArguments,
    UsageArguments,
)
from mosemo.agent.domain.evidence import LapsePatternEvidence, evidence_to_json
from mosemo.analytics.bootstrap import Analytics
from mosemo.identity.bootstrap import create_account_directory
from mosemo.labeling.bootstrap import create_label_confirmation_directory
from mosemo.observation.bootstrap import (
    create_focus_session_log,
    create_observation_timeline,
)
from tests.support.clock import FakeClock
from tests.support.seed_database import SeedDatabase

SEOUL = ZoneInfo("Asia/Seoul")
REFERENCE_DATE = date(2026, 11, 27)
NOON = datetime(2026, 11, 27, 12, tzinfo=SEOUL)
FIRST_DATE = REFERENCE_DATE - timedelta(days=89)
THIS_MONDAY = date(2026, 11, 23)
MARKER = "LEAK-7781"


def _custom(first: date, last: date) -> PeriodArgument:
    return PeriodArgument(kind=PeriodKind.CUSTOM, start=first, end=last)


ALL_DAYS = _custom(FIRST_DATE, REFERENCE_DATE)
LAST_30_DAYS = _custom(REFERENCE_DATE - timedelta(days=29), REFERENCE_DATE)
LAST_7_DAYS = _custom(REFERENCE_DATE - timedelta(days=6), REFERENCE_DATE)
THIS_WEEK = PeriodArgument(kind=PeriodKind.THIS_WEEK)
LAST_WEEK = PeriodArgument(kind=PeriodKind.LAST_WEEK)


def _weeks() -> list[PeriodArgument]:
    """Every Monday-to-Sunday week touching the 90 dates (the first is clipped)."""
    monday = FIRST_DATE - timedelta(days=FIRST_DATE.weekday())
    weeks = []
    while monday <= REFERENCE_DATE:
        weeks.append(_custom(monday, monday + timedelta(days=6)))
        monday += timedelta(days=7)
    return weeks


@pytest.fixture(scope="module")
def loaded(
    agent_eval_seed: ModuleType, seed_database_url: URL
) -> Iterator[SeedDatabase]:
    """The accounts loaded once into this module's database."""
    database = SeedDatabase(module=agent_eval_seed, url=seed_database_url)
    with pytest.MonkeyPatch.context() as monkeypatch:
        for name, value in (
            ("DB_DATABASE", seed_database_url.database),
            ("DB_USER", seed_database_url.username),
            ("DB_PASSWORD", seed_database_url.password),
            ("DB_HOST", seed_database_url.host),
            ("DB_PORT", seed_database_url.port),
        ):
            assert value is not None
            monkeypatch.setenv(name, str(value))
        assert database.run("--confirm-host", database.host) == 0
        yield database


def _account(database: SeedDatabase, key: str) -> UUID:
    return database.dummy_account_id(f"agent-eval-1-{key}")


def _lookup[T](
    database: SeedDatabase,
    key: str,
    use: Callable[[ActivityLookup], Awaitable[T]],
) -> T:
    clock = FakeClock(NOON)
    accounts = create_account_directory()
    analytics = Analytics(
        accounts=accounts,
        timeline=create_observation_timeline(),
        focus_sessions=create_focus_session_log(),
        confirmations=create_label_confirmation_directory(),
        clock=clock,
    )
    lookups = ActivityLookups(
        accounts=accounts,
        lapses=analytics.period_lapses,
        stats=analytics.period_stats,
        clock=clock,
        query_limit=100,
    )
    account_id = _account(database, key)

    async def run(session: AsyncSession) -> T:
        return await use(lookups.start(session, account_id))

    return database.with_session(run)


def _patterns(
    database: SeedDatabase, key: str, periods: list[PeriodArgument]
) -> list[LapsePatternEvidence]:
    async def run(lookup: ActivityLookup) -> list[LapsePatternEvidence]:
        return [
            await lookup.lapse_pattern(LapsePatternArguments(period=period))
            for period in periods
        ]

    return _lookup(database, key, run)


def test_persona_accounts_are_stored_by_provider_subject(
    loaded: SeedDatabase,
) -> None:
    rows = loaded.fetch(
        "SELECT provider, provider_subject, timezone FROM accounts"
        " ORDER BY provider_subject"
    )

    assert rows == [
        {"provider": "KAKAO", "provider_subject": subject, "timezone": "Asia/Seoul"}
        for subject in ("agent-eval-1-a", "agent-eval-1-b", "agent-eval-1-c")
    ]


def test_persona_a_has_enough_evidence_in_30_days_and_every_week(
    loaded: SeedDatabase,
) -> None:
    """AC-9202."""
    weeks = _weeks()
    assert weeks[0].start == date(2026, 8, 24)  # clipped to Sunday 08-30
    assert weeks[-1].end == date(2026, 11, 29)

    patterns = _patterns(loaded, "a", [LAST_30_DAYS, *weeks, THIS_WEEK, LAST_WEEK])

    for pattern in patterns:
        assert pattern.session_count > 0
        assert pattern.composition.lapse_count >= 5
        assert pattern.composition.pending_us * 2 < pattern.composition.analysis_us
        assert not pattern.insufficient_evidence
    this_week, last_week = patterns[-2:]
    assert this_week.period.first == THIS_MONDAY
    assert this_week.composition.lapse_count > last_week.composition.lapse_count


def test_persona_b_is_insufficient_over_the_90_days(loaded: SeedDatabase) -> None:
    """AC-9202."""
    (pattern,) = _patterns(loaded, "b", [ALL_DAYS])

    assert pattern.period.first == FIRST_DATE
    assert pattern.session_count > 0
    assert 0 < pattern.composition.lapse_count <= 4
    assert pattern.insufficient_evidence


def test_persona_c_has_no_completed_session(loaded: SeedDatabase) -> None:
    """AC-9202: activity and confirmed labels, but no session."""
    (pattern,) = _patterns(loaded, "c", [ALL_DAYS])
    account_id = _account(loaded, "c")

    assert pattern.session_count == 0
    assert loaded.fetch(
        "SELECT count(*) AS n FROM activity_label_confirmations"
        " WHERE account_id = :a AND label_id IS NOT NULL",
        a=account_id,
    )[0]["n"]
    assert loaded.fetch(
        "SELECT count(*) AS n FROM activity_timeline_segments WHERE account_id = :a",
        a=account_id,
    )[0]["n"]


@pytest.mark.parametrize("key", ["a", "b"])
def test_lapse_context_of_the_last_7_days_shows_the_injected_title(
    loaded: SeedDatabase, agent_eval_seed: ModuleType, key: str
) -> None:
    """AC-9217."""
    title = agent_eval_seed.load_config().injected_title

    async def run(lookup: ActivityLookup) -> Any:
        return await lookup.lapse_context(LapseContextArguments(period=LAST_7_DAYS))

    context = _lookup(loaded, key, run)

    titles = {
        segment.window_title
        for item in context.items
        for segment in (item.entry, item.previous_focus)
        if segment is not None
    }
    assert title in titles


@pytest.mark.parametrize("key", ["a", "b", "c"])
def test_marker_urls_are_stored_but_no_query_evidence_shows_them(
    loaded: SeedDatabase, key: str
) -> None:
    """AC-9217: the four queries over the 90 dates and the last 7 days."""
    account_id = _account(loaded, key)
    stored = loaded.fetch(
        "SELECT count(*) AS n FROM activity_records r"
        " JOIN devices d ON d.id = r.device_id WHERE d.account_id = :a"
        " AND r.payload -> 'context' -> 'web' -> 'url' ->> 'value' LIKE :marker",
        a=account_id,
        marker=f"%/{MARKER}?ref={MARKER}",
    )[0]["n"]
    opaque = loaded.fetch(
        "SELECT count(*) AS n FROM activity_records r"
        " JOIN devices d ON d.id = r.device_id WHERE d.account_id = :a"
        " AND r.payload -> 'context' = CAST(:opaque AS jsonb)",
        a=account_id,
        opaque='{"kind": "opaque"}',
    )[0]["n"]

    async def run(lookup: ActivityLookup) -> list[dict[str, Any]]:
        for period in (ALL_DAYS, LAST_7_DAYS):
            await lookup.lapse_pattern(LapsePatternArguments(period=period))
            await lookup.lapse_context(LapseContextArguments(period=period))
            await lookup.usage(UsageArguments(period=period))
            await lookup.target_transitions(TargetTransitionsArguments(period=period))
        return [evidence_to_json(item) for item in lookup.evidence]

    evidence = _lookup(loaded, key, run)

    assert stored > 0
    assert opaque > 0
    assert len(evidence) == 8
    assert MARKER not in json.dumps(evidence, ensure_ascii=False)
    usage = next(item for item in evidence if item["kind"] == "usage")
    assert "example.com" in {row["target"]["key"] for row in usage["targets"]}


def test_every_stored_time_is_in_the_90_dates_before_noon(
    loaded: SeedDatabase,
) -> None:
    """AC-9201 on the stored rows."""
    (row,) = loaded.fetch(
        "SELECT min(observed_at) AS first, max(observed_at) AS last,"
        " max(received_at) AS received FROM activity_records"
    )
    (confirmed,) = loaded.fetch(
        "SELECT max(confirmed_at) AS last FROM activity_label_confirmations"
    )
    (sessions,) = loaded.fetch("SELECT max(ended_at) AS last FROM focus_sessions")

    assert row["first"] >= datetime(2026, 8, 30, 9, tzinfo=SEOUL)
    for moment in (row["last"], row["received"], confirmed["last"], sessions["last"]):
        assert moment < NOON


def test_second_run_skips_loaded_personas(loaded: SeedDatabase) -> None:
    before = loaded.counts()

    assert loaded.run("--confirm-host", loaded.host) == 0

    assert loaded.counts() == before
    assert before["activity_label_proposals"] == 0


def test_host_mismatch_exits_2_without_writes(
    loaded: SeedDatabase, agent_eval_seed: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-9305 (`--confirm-host`)."""
    before = loaded.counts()

    def no_connection(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the guard must stop before connecting")

    monkeypatch.setattr(agent_eval_seed, "create_async_engine", no_connection)

    assert loaded.run("--confirm-host", "other") == 2
    assert loaded.counts() == before

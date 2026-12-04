"""Period aggregates other contexts read inside their own transaction.

The caller opens the transaction (the agent's activity query uses one
`consistent_snapshot` per query) and these collaborators never open one. A
period is an inclusive range of account-timezone dates.
"""

import logging
from collections.abc import Sequence
from time import perf_counter
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.analytics.application.reads import StoredStatsLookup
from mosemo.analytics.application.source_loader import (
    LoadedSource,
    SourceSnapshotLoader,
    elapsed_ms,
)
from mosemo.analytics.domain.daily_stats import DailyStats, DailyStatsCalculator
from mosemo.analytics.domain.markers import MarkScope
from mosemo.analytics.domain.period_insights import (
    AnalyzedSession,
    LapseContextItem,
    LapsePattern,
    Period,
    PeriodTransitions,
    PeriodUsage,
    SessionSelection,
    check_bin_minutes,
    lapse_context,
    lapse_pattern,
    period_transitions,
    period_usage,
)
from mosemo.analytics.domain.session_analysis import SessionAnalyzer
from mosemo.analytics.domain.source import DayWindow
from mosemo.identity.public import AccountDirectory
from mosemo.observation.public import FocusSessionLog
from mosemo.shared.application.clock import Clock

logger = logging.getLogger(__name__)


def log_period_read(
    operation: str,
    *,
    loaded: Sequence[LoadedSource],
    stored_count: int,
    compute_ms: float,
) -> None:
    """One line per period aggregate without account, date, URL or title
    (docs/logging.md)."""
    logger.info(
        "analytics period read",
        extra={
            "operation": operation,
            "computed_count": len(loaded),
            "stored_count": stored_count,
            "source_read_ms": round(sum(item.read_ms for item in loaded), 3),
            "snapshot_build_ms": round(sum(item.build_ms for item in loaded), 3),
            "compute_ms": compute_ms,
            "segment_count": sum(len(item.snapshot.segments) for item in loaded),
        },
    )


class PeriodLapseReader:
    """Lapse pattern and lapse context of the completed sessions started on the
    period's dates, built from each session's `SessionAnalyzer` result."""

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        focus_sessions: FocusSessionLog,
        loader: SourceSnapshotLoader,
        analyzer: SessionAnalyzer,
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._focus_sessions = focus_sessions
        self._loader = loader
        self._analyzer = analyzer
        self._clock = clock

    async def lapse_pattern(
        self,
        db_session: AsyncSession,
        account_id: UUID,
        *,
        sessions: SessionSelection,
        bin_minutes: int,
    ) -> LapsePattern:
        """`bin_minutes` must divide 60 (`ValueError`). Raises identity's
        `AccountNotFoundError`."""
        check_bin_minutes(bin_minutes)
        loaded, analyzed, analyze_ms = await self._analyze(
            db_session, account_id, sessions=sessions
        )
        computing = perf_counter()
        pattern = lapse_pattern(
            [session.analysis for session in analyzed], bin_minutes=bin_minutes
        )
        log_period_read(
            "analytics_lapse_pattern",
            loaded=loaded,
            stored_count=0,
            compute_ms=round(analyze_ms + elapsed_ms(computing), 3),
        )
        return pattern

    async def lapse_context(
        self,
        db_session: AsyncSession,
        account_id: UUID,
        *,
        sessions: SessionSelection,
        entry_target: str | None = None,
        limit: int,
    ) -> tuple[LapseContextItem, ...]:
        """`entry_target` is a lapse entry target key (None: every target);
        the `limit` latest lapses come in ascending start order. Raises
        identity's `AccountNotFoundError`."""
        loaded, analyzed, analyze_ms = await self._analyze(
            db_session, account_id, sessions=sessions
        )
        computing = perf_counter()
        items = lapse_context(analyzed, entry_target=entry_target, limit=limit)
        log_period_read(
            "analytics_lapse_context",
            loaded=loaded,
            stored_count=0,
            compute_ms=round(analyze_ms + elapsed_ms(computing), 3),
        )
        return items

    async def _analyze(
        self,
        db_session: AsyncSession,
        account_id: UUID,
        *,
        sessions: SessionSelection,
    ) -> tuple[list[LoadedSource], list[AnalyzedSession], float]:
        """Each selected session analysed as the focus session analysis read
        does it, in start order, with the milliseconds spent analysing."""
        period = sessions.period
        label_id = sessions.label_id
        now = self._clock()
        timezone = await self._accounts.get_timezone(db_session, account_id)
        views = await self._focus_sessions.list_completed_started_between(
            db_session,
            account_id,
            start=DayWindow.of(timezone, period.first).start,
            end=DayWindow.of(timezone, period.last).end,
        )
        loaded: list[LoadedSource] = []
        analyzed: list[AnalyzedSession] = []
        analyze_ms = 0.0
        for view in views:
            if label_id is not None and view.label_id != label_id:
                continue
            source = await self._loader.load_session(
                db_session, account_id, session=view, timezone=timezone, now=now
            )
            loaded.append(source)
            snapshot = source.snapshot
            session = snapshot.sessions[0]
            computing = perf_counter()
            analysis = self._analyzer.analyze(snapshot, session)
            analyze_ms += elapsed_ms(computing)
            analyzed.append(AnalyzedSession(id=session.id, analysis=analysis))
        return loaded, analyzed, analyze_ms


class PeriodStatsReader:
    """Period usage and target transitions summed from each date's daily stats,
    each date taking its source as `GetDailyStats` does."""

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        loader: SourceSnapshotLoader,
        calculator: DailyStatsCalculator,
        stored_stats: StoredStatsLookup,
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._loader = loader
        self._calculator = calculator
        self._stored_stats = stored_stats
        self._clock = clock

    async def usage(
        self, db_session: AsyncSession, account_id: UUID, *, period: Period
    ) -> PeriodUsage:
        """Raises identity's `AccountNotFoundError`."""
        days = await self._daily_stats(
            db_session,
            account_id,
            period=period,
            operation="analytics_period_usage",
        )
        return period_usage(days)

    async def target_transitions(
        self, db_session: AsyncSession, account_id: UUID, *, period: Period
    ) -> PeriodTransitions:
        """Raises identity's `AccountNotFoundError`."""
        days = await self._daily_stats(
            db_session,
            account_id,
            period=period,
            operation="analytics_period_transitions",
        )
        return period_transitions(days)

    async def _daily_stats(
        self,
        db_session: AsyncSession,
        account_id: UUID,
        *,
        period: Period,
        operation: str,
    ) -> list[DailyStats]:
        """Each date's stats in date order: a future date is empty, a past date
        uses its stored row when current, otherwise it is computed."""
        now = self._clock()
        timezone = await self._accounts.get_timezone(db_session, account_id)
        today = MarkScope.date_of(timezone, now)
        loaded: list[LoadedSource] = []
        stored_count = 0
        compute_ms = 0.0
        days: list[DailyStats] = []
        for day in period.days():
            if day > today:
                days.append(DailyStats.empty())
                continue
            stored = await self._stored_stats.find_usable(
                db_session, account_id, day=day, today=today, timezone=timezone
            )
            if stored is not None:
                stored_count += 1
                days.append(stored.stats)
                continue
            window = DayWindow.of(timezone, day)
            source = await self._loader.load_day(
                db_session, account_id, timezone=timezone, window=window, now=now
            )
            loaded.append(source)
            computing = perf_counter()
            days.append(self._calculator.compute(source.snapshot, window))
            compute_ms += elapsed_ms(computing)
        log_period_read(
            operation,
            loaded=loaded,
            stored_count=stored_count,
            compute_ms=round(compute_ms, 3),
        )
        return days

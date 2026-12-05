"""활동 조회: the four activity queries the model calls while answering one
question, bound to the asking account and the answer job's lookup session.

Each query counts against the question's limit (rejected ones too), opens one
`consistent_snapshot`, reads an analytics period aggregate and closes it, and
keeps its result as answer evidence in the order the queries ran, telling the
answer job each one as it is recorded. Queries run one at a time.
"""

from collections.abc import Awaitable, Callable
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.domain.activity_queries import (
    DEFAULT_QUERY_LIMIT,
    LAPSE_CONTEXT_LIMIT,
    EvidenceListener,
    LapseContextArguments,
    LapsePatternArguments,
    PeriodArgument,
    QueryLedger,
    QueryRange,
    TargetTransitionsArguments,
    UsageArguments,
    checked_bin_minutes,
    ignore_evidence,
)
from mosemo.agent.domain.evidence import (
    AppUsage,
    Composition,
    Distraction,
    Elapsed,
    ElapsedBin,
    Evidence,
    EvidencePeriod,
    LapseContextEvidence,
    LapseContextItem,
    LapsePatternEvidence,
    Returns,
    SegmentContext,
    Target,
    TargetCount,
    TargetKind,
    TargetTransitionsEvidence,
    TargetUsage,
    UsageEvidence,
    is_insufficient,
)
from mosemo.analytics.public import LapseContextItem as AnalyticsLapseItem
from mosemo.analytics.public import (
    LapsePattern,
    NamedTarget,
    Period,
    PeriodLapseReader,
    PeriodStatsReader,
    PeriodTransitions,
    PeriodUsage,
    SessionSelection,
)
from mosemo.analytics.public import SegmentContext as AnalyticsSegment
from mosemo.analytics.public import TargetCount as AnalyticsTargetCount
from mosemo.identity.public import AccountDirectory
from mosemo.platform.database.transactions import consistent_snapshot
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.use_case import UseCase

# -- analytics results as answer evidence -------------------------------------


def _target(target: NamedTarget | None) -> Target | None:
    if target is None:
        return None
    return Target(
        kind=TargetKind(target.kind.value),
        key=target.key,
        display_name=target.display_name,
    )


def _counts(rows: tuple[AnalyticsTargetCount, ...]) -> tuple[TargetCount, ...]:
    return tuple(
        TargetCount(target=_target(row.target), count=row.count) for row in rows
    )


def lapse_pattern_evidence(
    pattern: LapsePattern, *, period: EvidencePeriod, label_id: UUID | None
) -> LapsePatternEvidence:
    source = pattern.composition
    composition = Composition(
        analysis_us=pattern.analysis_us,
        focus_us=source.focus_us,
        lapse_us=source.lapse_us,
        unclassified_us=source.unclassified_us,
        pending_us=source.pending_us,
        opaque_us=source.opaque_us,
        unobserved_us=source.unobserved_us,
        lapse_count=source.lapse_count,
    )
    returns = pattern.returns
    return LapsePatternEvidence(
        period=period,
        label_id=label_id,
        session_count=pattern.session_count,
        composition=composition,
        entry_targets=_counts(pattern.entry_targets),
        distractions=tuple(
            Distraction(
                target=_target(row.target), entries=row.entries, lapse_us=row.lapse_us
            )
            for row in pattern.distractions
        ),
        previous_focus_targets=_counts(pattern.previous_focus_targets),
        elapsed=Elapsed(
            bin_minutes=pattern.elapsed.bin_minutes,
            bins=tuple(
                ElapsedBin(
                    from_minutes=row.from_minutes,
                    to_minutes=row.to_minutes,
                    count=row.count,
                )
                for row in pattern.elapsed.bins
            ),
        ),
        returns=Returns(
            returned_count=returns.returned_count,
            returned_lapse_us=returns.returned_lapse_us,
            unreturned_count=returns.unreturned_count,
            unreturned_lapse_us=returns.unreturned_lapse_us,
        ),
        insufficient_evidence=is_insufficient(composition),
    )


def _segment(segment: AnalyticsSegment) -> SegmentContext:
    return SegmentContext(
        target=_target(segment.target),
        host=segment.host,
        window_title=segment.window_title,
        tab_title=segment.tab_title,
        label_id=segment.label_id,
    )


def _context_item(item: AnalyticsLapseItem) -> LapseContextItem:
    previous = item.previous_focus
    return LapseContextItem(
        focus_session_id=item.focus_session_id,
        started_at=item.started_at,
        previous_focus=_segment(previous) if previous is not None else None,
        entry=_segment(item.entry),
    )


def usage_evidence(usage: PeriodUsage, *, period: EvidencePeriod) -> UsageEvidence:
    return UsageEvidence(
        period=period,
        apps=tuple(
            AppUsage(bundle_id=row.app, display_name=row.name, duration_us=row.us)
            for row in usage.apps
        ),
        targets=tuple(
            TargetUsage(
                target=Target(
                    kind=TargetKind(row.target.kind.value),
                    key=row.target.key,
                    display_name=row.target.display_name,
                ),
                duration_us=row.us,
            )
            for row in usage.targets
        ),
        unknown_app_us=usage.unknown_app_us,
        opaque_us=usage.opaque_us,
        observed_us=usage.observed_us,
        browser_without_url_us=usage.browser_without_url_us,
    )


def transitions_evidence(
    transitions: PeriodTransitions, *, period: EvidencePeriod
) -> TargetTransitionsEvidence:
    return TargetTransitionsEvidence(
        period=period,
        count=transitions.count,
        short_dwell_count=transitions.short_dwell_count,
    )


def _analytics_period(period: EvidencePeriod) -> Period:
    return Period(first=period.first, last=period.last)


# -- one question's queries ----------------------------------------------------


class AccountCalendar:
    """The account-timezone date of now and what a period argument reads."""

    def __init__(self, *, accounts: AccountDirectory, clock: Clock) -> None:
        self._accounts = accounts
        self._clock = clock

    async def range_of(
        self, db_session: AsyncSession, account_id: UUID, *, argument: PeriodArgument
    ) -> QueryRange:
        """Inside the caller's snapshot. Raises `QueryArgumentRejectedError` and
        identity's `AccountNotFoundError`."""
        timezone = await self._accounts.get_timezone(db_session, account_id)
        today = self._clock().astimezone(ZoneInfo(timezone.value)).date()
        return QueryRange.of(argument, today=today)


class LapsePatternLookup(UseCase):
    def __init__(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        ledger: QueryLedger,
        calendar: AccountCalendar,
        lapses: PeriodLapseReader,
    ) -> None:
        self._db_session = db_session
        self._account_id = account_id
        self._ledger = ledger
        self._calendar = calendar
        self._lapses = lapses

    async def execute(self, arguments: LapsePatternArguments) -> LapsePatternEvidence:
        self._ledger.start_query()
        bin_minutes = checked_bin_minutes(arguments.bin_minutes)
        label_id = arguments.label_id
        async with consistent_snapshot(self._db_session):
            scope = await self._calendar.range_of(
                self._db_session, self._account_id, argument=arguments.period
            )
            if scope.outside:
                evidence = LapsePatternEvidence.empty(
                    scope.period, label_id=label_id, bin_minutes=bin_minutes
                )
            else:
                pattern = await self._lapses.lapse_pattern(
                    self._db_session,
                    self._account_id,
                    sessions=SessionSelection(
                        period=_analytics_period(scope.period), label_id=label_id
                    ),
                    bin_minutes=bin_minutes,
                )
                evidence = lapse_pattern_evidence(
                    pattern, period=scope.period, label_id=label_id
                )
        self._ledger.record(evidence)
        return evidence


class LapseContextLookup(UseCase):
    def __init__(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        ledger: QueryLedger,
        calendar: AccountCalendar,
        lapses: PeriodLapseReader,
    ) -> None:
        self._db_session = db_session
        self._account_id = account_id
        self._ledger = ledger
        self._calendar = calendar
        self._lapses = lapses

    async def execute(self, arguments: LapseContextArguments) -> LapseContextEvidence:
        self._ledger.start_query()
        items: tuple[AnalyticsLapseItem, ...] = ()
        async with consistent_snapshot(self._db_session):
            scope = await self._calendar.range_of(
                self._db_session, self._account_id, argument=arguments.period
            )
            if not scope.outside:
                items = await self._lapses.lapse_context(
                    self._db_session,
                    self._account_id,
                    sessions=SessionSelection(
                        period=_analytics_period(scope.period),
                        label_id=arguments.label_id,
                    ),
                    entry_target=arguments.entry_target,
                    limit=LAPSE_CONTEXT_LIMIT,
                )
        evidence = LapseContextEvidence(
            period=scope.period,
            label_id=arguments.label_id,
            entry_target=arguments.entry_target,
            items=tuple(_context_item(item) for item in items),
        )
        self._ledger.record(evidence)
        return evidence


class UsageLookup(UseCase):
    def __init__(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        ledger: QueryLedger,
        calendar: AccountCalendar,
        stats: PeriodStatsReader,
    ) -> None:
        self._db_session = db_session
        self._account_id = account_id
        self._ledger = ledger
        self._calendar = calendar
        self._stats = stats

    async def execute(self, arguments: UsageArguments) -> UsageEvidence:
        self._ledger.start_query()
        async with consistent_snapshot(self._db_session):
            scope = await self._calendar.range_of(
                self._db_session, self._account_id, argument=arguments.period
            )
            if scope.outside:
                evidence = UsageEvidence(period=scope.period)
            else:
                usage = await self._stats.usage(
                    self._db_session,
                    self._account_id,
                    period=_analytics_period(scope.period),
                )
                evidence = usage_evidence(usage, period=scope.period)
        self._ledger.record(evidence)
        return evidence


class TargetTransitionsLookup(UseCase):
    def __init__(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        ledger: QueryLedger,
        calendar: AccountCalendar,
        stats: PeriodStatsReader,
    ) -> None:
        self._db_session = db_session
        self._account_id = account_id
        self._ledger = ledger
        self._calendar = calendar
        self._stats = stats

    async def execute(
        self, arguments: TargetTransitionsArguments
    ) -> TargetTransitionsEvidence:
        self._ledger.start_query()
        async with consistent_snapshot(self._db_session):
            scope = await self._calendar.range_of(
                self._db_session, self._account_id, argument=arguments.period
            )
            if scope.outside:
                evidence = TargetTransitionsEvidence(period=scope.period)
            else:
                transitions = await self._stats.target_transitions(
                    self._db_session,
                    self._account_id,
                    period=_analytics_period(scope.period),
                )
                evidence = transitions_evidence(transitions, period=scope.period)
        self._ledger.record(evidence)
        return evidence


class ActivityLookup:
    """The four queries of one question as "arguments → result" callables,
    with the answer evidence and query count they produced so far."""

    def __init__(
        self,
        *,
        ledger: QueryLedger,
        lapse_pattern: LapsePatternLookup,
        lapse_context: LapseContextLookup,
        usage: UsageLookup,
        target_transitions: TargetTransitionsLookup,
    ) -> None:
        self._ledger = ledger
        self.lapse_pattern: Callable[
            [LapsePatternArguments], Awaitable[LapsePatternEvidence]
        ] = lapse_pattern.execute
        self.lapse_context: Callable[
            [LapseContextArguments], Awaitable[LapseContextEvidence]
        ] = lapse_context.execute
        self.usage: Callable[[UsageArguments], Awaitable[UsageEvidence]] = usage.execute
        self.target_transitions: Callable[
            [TargetTransitionsArguments], Awaitable[TargetTransitionsEvidence]
        ] = target_transitions.execute

    @property
    def evidence(self) -> tuple[Evidence, ...]:
        """Successful query results in the order they ran."""
        return self._ledger.evidence

    @property
    def query_count(self) -> int:
        """Every query called, rejected ones and the one over the limit too."""
        return self._ledger.count


class ActivityLookups:
    """Starts the activity lookup of each question; built once at assembly."""

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        lapses: PeriodLapseReader,
        stats: PeriodStatsReader,
        clock: Clock,
    ) -> None:
        self._calendar = AccountCalendar(accounts=accounts, clock=clock)
        self._lapses = lapses
        self._stats = stats

    def start(
        self,
        db_session: AsyncSession,
        account_id: UUID,
        *,
        query_limit: int = DEFAULT_QUERY_LIMIT,
        on_evidence: EvidenceListener = ignore_evidence,
    ) -> ActivityLookup:
        """A lookup bound to `account_id` with one ledger for its four queries,
        at most `query_limit` of them; they run on `db_session` outside any
        transaction of the caller. Each query that keeps its result tells
        `on_evidence` as it records it; a rejected one tells nothing."""
        ledger = QueryLedger(limit=query_limit, on_record=on_evidence)
        calendar = self._calendar
        return ActivityLookup(
            ledger=ledger,
            lapse_pattern=LapsePatternLookup(
                db_session,
                account_id=account_id,
                ledger=ledger,
                calendar=calendar,
                lapses=self._lapses,
            ),
            lapse_context=LapseContextLookup(
                db_session,
                account_id=account_id,
                ledger=ledger,
                calendar=calendar,
                lapses=self._lapses,
            ),
            usage=UsageLookup(
                db_session,
                account_id=account_id,
                ledger=ledger,
                calendar=calendar,
                stats=self._stats,
            ),
            target_transitions=TargetTransitionsLookup(
                db_session,
                account_id=account_id,
                ledger=ledger,
                calendar=calendar,
                stats=self._stats,
            ),
        )

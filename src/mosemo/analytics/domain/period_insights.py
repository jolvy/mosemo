"""Period aggregates for the activity agent: lapse pattern, lapse context, period
usage and period transitions (activity agent PRD 「답변 근거」).

No result holds a URL: targets carry kind, key and display name, and a segment
context carries only its host and titles. Opaque activity never becomes a focus
or lapse piece, so it never reaches a lapse context.
"""

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID

from mosemo.analytics.domain.daily_stats import (
    AppUsage,
    DailyStats,
    ranked,
    short_dwell_count,
)
from mosemo.analytics.domain.session_analysis import (
    LapseEvidence,
    SessionAnalysis,
    TimeComposition,
    ranked_distractions,
)
from mosemo.analytics.domain.usage_targets import (
    LapseTarget,
    UsageTarget,
    UsageTargetKind,
    section,
    web_host,
)

MINUTE_US = 60_000_000
ELAPSED_LIMIT_MINUTES = 60


@dataclass(frozen=True, kw_only=True)
class Period:
    """Account-timezone dates from `first` to `last`, both included."""

    first: date
    last: date

    def __post_init__(self) -> None:
        if self.first > self.last:
            raise ValueError("a period must not end before it starts")

    def days(self) -> list[date]:
        span = (self.last - self.first).days
        return [self.first + timedelta(days=offset) for offset in range(span + 1)]


@dataclass(frozen=True, kw_only=True)
class SessionSelection:
    """The completed sessions started on the period's dates, of one session
    label or (None) of every label."""

    period: Period
    label_id: UUID | None = None


@dataclass(frozen=True, kw_only=True)
class NamedTarget:
    """A usage target with the name shown for it: an app's latest observed name
    (else its bundleId) or a site's Unicode host."""

    kind: UsageTargetKind
    key: str
    display_name: str


def named_target(
    target: LapseTarget | None, app_names: Mapping[str, str]
) -> NamedTarget | None:
    """`앱 미확인` and a missing target have no usage target and are None."""
    if not isinstance(target, UsageTarget):
        return None
    if target.kind is UsageTargetKind.APP:
        display_name = app_names.get(target.key, target.key)
    else:
        display_name = target.display_name()
    return NamedTarget(kind=target.kind, key=target.key, display_name=display_name)


@dataclass(frozen=True, kw_only=True)
class TargetCount:
    """Focus lapses per target; `target` None is `앱 미확인` or no target."""

    target: NamedTarget | None
    count: int


@dataclass(frozen=True, kw_only=True)
class NamedDistraction:
    target: NamedTarget | None
    entries: int
    lapse_us: int


@dataclass(frozen=True, kw_only=True)
class ElapsedBin:
    """`[from_minutes, to_minutes)`; `to_minutes` None is the bin after 60 minutes."""

    from_minutes: int
    to_minutes: int | None
    count: int


@dataclass(frozen=True, kw_only=True)
class ElapsedBins:
    bin_minutes: int
    bins: tuple[ElapsedBin, ...]


@dataclass(frozen=True, kw_only=True)
class ReturnTotals:
    returned_count: int = 0
    returned_lapse_us: int = 0
    unreturned_count: int = 0
    unreturned_lapse_us: int = 0


@dataclass(frozen=True, kw_only=True)
class LapsePattern:
    """Totals of the selected completed sessions' analyses.

    Each per-axis count (entry targets, previous focus targets, elapsed bins,
    returns) sums to `composition.lapse_count`.
    """

    session_count: int
    analysis_us: int
    composition: TimeComposition
    entry_targets: tuple[TargetCount, ...]
    distractions: tuple[NamedDistraction, ...]
    previous_focus_targets: tuple[TargetCount, ...]
    elapsed: ElapsedBins
    returns: ReturnTotals


@dataclass(frozen=True, kw_only=True)
class SegmentContext:
    """What a lapse context shows of one segment. Titles and host are None when
    they were not captured or were redacted."""

    target: NamedTarget | None
    host: str | None
    window_title: str | None
    tab_title: str | None
    label_id: str | None


@dataclass(frozen=True, kw_only=True)
class LapseContextItem:
    focus_session_id: str
    started_at: datetime
    previous_focus: SegmentContext | None
    entry: SegmentContext


@dataclass(frozen=True, kw_only=True)
class AnalyzedSession:
    """One completed session's ID with its session analysis."""

    id: str
    analysis: SessionAnalysis


@dataclass(frozen=True, kw_only=True)
class NamedTargetUsage:
    target: NamedTarget
    us: int


@dataclass(frozen=True, kw_only=True)
class PeriodUsage:
    """Daily usage summed over the period; rankings follow the daily stats."""

    apps: tuple[AppUsage, ...]
    targets: tuple[NamedTargetUsage, ...]
    unknown_app_us: int
    opaque_us: int
    observed_us: int
    browser_without_url_us: int


@dataclass(frozen=True, kw_only=True)
class PeriodTransitions:
    count: int
    short_dwell_count: int


def check_bin_minutes(bin_minutes: int) -> None:
    """A positive whole number of minutes dividing 60, else `ValueError`."""
    if (
        isinstance(bin_minutes, bool)
        or not isinstance(bin_minutes, int)
        or bin_minutes <= 0
        or ELAPSED_LIMIT_MINUTES % bin_minutes
    ):
        raise ValueError(f"bin_minutes must divide 60 minutes: {bin_minutes!r}")


def elapsed_bins(elapsed_us: Iterable[int], *, bin_minutes: int) -> ElapsedBins:
    """One bin per `bin_minutes` from 0 to 60 minutes and one after 60 minutes,
    each including its start and excluding its end; empty bins stay."""
    check_bin_minutes(bin_minutes)
    last = ELAPSED_LIMIT_MINUTES // bin_minutes
    counts = Counter(min(us // (bin_minutes * MINUTE_US), last) for us in elapsed_us)
    return ElapsedBins(
        bin_minutes=bin_minutes,
        bins=tuple(
            ElapsedBin(
                from_minutes=index * bin_minutes,
                to_minutes=(index + 1) * bin_minutes if index < last else None,
                count=counts[index],
            )
            for index in range(last + 1)
        ),
    )


def return_totals(lapses: Iterable[LapseEvidence]) -> ReturnTotals:
    returned = [lapse.lapse_us for lapse in lapses if lapse.returned]
    unreturned = [lapse.lapse_us for lapse in lapses if not lapse.returned]
    return ReturnTotals(
        returned_count=len(returned),
        returned_lapse_us=sum(returned),
        unreturned_count=len(unreturned),
        unreturned_lapse_us=sum(unreturned),
    )


def merged_app_names(analyses: Iterable[SessionAnalysis]) -> dict[str, str]:
    """Each bundleId's name in the latest of the sessions (start order) naming it."""
    names: dict[str, str] = {}
    for analysis in analyses:
        names.update(analysis.app_names)
    return names


def target_counts(
    targets: Iterable[LapseTarget | None], app_names: Mapping[str, str]
) -> tuple[TargetCount, ...]:
    """Count descending, then key ascending; the None target comes last on ties."""
    counts = Counter(
        target if isinstance(target, UsageTarget) else None for target in targets
    )
    rows = sorted(
        counts.items(),
        key=lambda pair: (-pair[1], pair[0] is None, pair[0].key if pair[0] else ""),
    )
    return tuple(
        TargetCount(target=named_target(target, app_names), count=count)
        for target, count in rows
    )


def lapse_pattern(
    analyses: Sequence[SessionAnalysis], *, bin_minutes: int
) -> LapsePattern:
    """`analyses` in session start order; no session gives every value 0."""
    composition = TimeComposition()
    distractions: dict[LapseTarget, list[int]] = {}
    for analysis in analyses:
        composition = composition.plus(analysis.composition)
        for row in analysis.distractions:
            total = distractions.setdefault(row.target, [0, 0])
            total[0] += row.entries
            total[1] += row.lapse_us
    lapses = [lapse for analysis in analyses for lapse in analysis.lapses]
    names = merged_app_names(analyses)
    return LapsePattern(
        session_count=len(analyses),
        analysis_us=sum(analysis.analysis_us for analysis in analyses),
        composition=composition,
        entry_targets=target_counts((lapse.entry_target for lapse in lapses), names),
        distractions=tuple(
            NamedDistraction(
                target=named_target(row.target, names),
                entries=row.entries,
                lapse_us=row.lapse_us,
            )
            for row in ranked_distractions(distractions)
        ),
        previous_focus_targets=target_counts(
            (lapse.previous_focus_target for lapse in lapses), names
        ),
        elapsed=elapsed_bins(
            (lapse.elapsed_us for lapse in lapses), bin_minutes=bin_minutes
        ),
        returns=return_totals(lapses),
    )


def captured_value(field: Mapping[str, object]) -> str | None:
    value = field.get("value")
    if field.get("status") != "captured" or not isinstance(value, str):
        return None
    return value


def segment_context(
    target: LapseTarget,
    context: Mapping[str, object] | None,
    *,
    label_id: str | None,
    app_names: Mapping[str, str],
) -> SegmentContext:
    """The target, host and titles of a detailed activity; the URL's path and
    query are dropped and only its host is kept."""
    window = section(context, "window")
    web = section(context, "web")
    browser = web.get("kind") == "browser"
    url = captured_value(section(web, "url")) if browser else None
    return SegmentContext(
        target=named_target(target, app_names),
        host=web_host(url) if url is not None else None,
        window_title=captured_value(section(window, "title"))
        if window.get("status") == "captured"
        else None,
        tab_title=captured_value(section(web, "tabTitle")) if browser else None,
        label_id=label_id,
    )


def context_item(
    session_id: str, lapse: LapseEvidence, *, app_names: Mapping[str, str]
) -> LapseContextItem:
    previous = None
    if lapse.previous_focus_target is not None:
        previous = segment_context(
            lapse.previous_focus_target,
            lapse.previous_focus_context,
            label_id=lapse.previous_focus_label_id,
            app_names=app_names,
        )
    return LapseContextItem(
        focus_session_id=session_id,
        started_at=lapse.start,
        previous_focus=previous,
        entry=segment_context(
            lapse.entry_target,
            lapse.entry_context,
            label_id=lapse.entry_label_id,
            app_names=app_names,
        ),
    )


def lapse_context(
    sessions: Sequence[AnalyzedSession], *, entry_target: str | None, limit: int
) -> tuple[LapseContextItem, ...]:
    """Each focus lapse entering `entry_target` (a target key; None is every
    target), the `limit` latest by start, in ascending start order."""
    if limit < 0:
        raise ValueError(f"limit must not be negative: {limit!r}")
    names = merged_app_names(session.analysis for session in sessions)
    chosen = [
        (session.id, lapse)
        for session in sessions
        for lapse in session.analysis.lapses
        if entry_target is None or lapse.entry_target.key == entry_target
    ]
    chosen.sort(key=lambda pair: pair[1].start)
    latest = chosen[max(len(chosen) - limit, 0) :]
    return tuple(
        context_item(session_id, lapse, app_names=names) for session_id, lapse in latest
    )


def period_usage(days: Sequence[DailyStats]) -> PeriodUsage:
    """`days` in date order; an app shows its name on the latest date naming it."""
    apps: Counter[str] = Counter()
    targets: Counter[UsageTarget] = Counter()
    names: dict[str, str] = {}
    for stats in days:
        names.update(stats.app_names())
        for row in stats.usage.apps:
            apps[row.app] += row.us
        for row in stats.usage.targets:
            targets[row.target] += row.us
    return PeriodUsage(
        apps=tuple(
            AppUsage(app=app, name=names.get(app, app), us=us)
            for app, us in ranked(apps, key=str)
        ),
        targets=tuple(
            NamedTargetUsage(target=named, us=us)
            for target, us in ranked(targets, key=lambda target: target.key)
            if (named := named_target(target, names)) is not None
        ),
        unknown_app_us=sum(stats.usage.unknown_app_us for stats in days),
        opaque_us=sum(stats.usage.opaque_us for stats in days),
        observed_us=sum(stats.usage.observed_us for stats in days),
        browser_without_url_us=sum(
            stats.auxiliary.browser_without_url_us for stats in days
        ),
    )


def period_transitions(days: Iterable[DailyStats]) -> PeriodTransitions:
    count = short = 0
    for stats in days:
        count += len(stats.target_transitions)
        short += short_dwell_count(stats.target_transitions)
    return PeriodTransitions(count=count, short_dwell_count=short)

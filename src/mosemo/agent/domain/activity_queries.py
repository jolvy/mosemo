"""The arguments of the activity queries the model calls, how a period argument
becomes account-timezone dates, and the per-question query count.

A query is bound to one account, so no argument names an account. The period
is the only required argument and uses only dates and an enumeration.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import StrEnum
from uuid import UUID

from mosemo.agent.domain.evidence import Evidence, EvidencePeriod

QUERY_WINDOW_DAYS = 90
LAST_30_DAYS = 30
DEFAULT_QUERY_LIMIT = 12
LAPSE_CONTEXT_LIMIT = 50
DEFAULT_BIN_MINUTES = 10
ALLOWED_BIN_MINUTES = (5, 10, 15, 30)


class QueryArgumentRejectedError(Exception):
    """A query refused its arguments; the message tells the model what to fix.

    It is not an unexpected failure: the model may call the query again.
    """


class QueryLimitExceededError(Exception):
    """One question called more activity queries than its limit allows."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"a question may run at most {limit} activity queries")
        self.limit = limit


class PeriodKind(StrEnum):
    """The first value needs no date, so a bare kind is always a valid period."""

    TODAY = "today"
    YESTERDAY = "yesterday"
    THIS_WEEK = "this_week"
    LAST_WEEK = "last_week"
    LAST_30_DAYS = "last_30_days"
    CUSTOM = "custom"


@dataclass(frozen=True, kw_only=True)
class PeriodArgument:
    """`start` and `end` (both included) are read only for `CUSTOM`."""

    kind: PeriodKind
    start: date | None = None
    end: date | None = None

    def dates(self, *, today: date) -> EvidencePeriod:
        """The account-timezone dates of this period; a week starts on Monday
        and this week ends today, and the last 30 days end today."""
        monday = today - timedelta(days=today.weekday())
        match self.kind:
            case PeriodKind.TODAY:
                return EvidencePeriod(first=today, last=today)
            case PeriodKind.YESTERDAY:
                yesterday = today - timedelta(days=1)
                return EvidencePeriod(first=yesterday, last=yesterday)
            case PeriodKind.THIS_WEEK:
                return EvidencePeriod(first=monday, last=today)
            case PeriodKind.LAST_WEEK:
                return EvidencePeriod(
                    first=monday - timedelta(days=7), last=monday - timedelta(days=1)
                )
            case PeriodKind.LAST_30_DAYS:
                return EvidencePeriod(
                    first=today - timedelta(days=LAST_30_DAYS - 1), last=today
                )
            case PeriodKind.CUSTOM:
                return self._custom_dates()

    def _custom_dates(self) -> EvidencePeriod:
        if self.start is None or self.end is None:
            raise QueryArgumentRejectedError(
                "a custom period needs both start and end dates"
            )
        if self.start > self.end:
            raise QueryArgumentRejectedError(
                "a custom period must not start after its end"
            )
        return EvidencePeriod(first=self.start, last=self.end)


@dataclass(frozen=True, kw_only=True)
class QueryRange:
    """What a query reads. `period` is the part of the requested dates inside
    the last 90 dates up to today; when no date is inside, `outside` is True,
    nothing is read and `period` stays the requested dates."""

    period: EvidencePeriod
    outside: bool

    @staticmethod
    def of(argument: PeriodArgument, *, today: date) -> QueryRange:
        requested = argument.dates(today=today)
        first = max(requested.first, today - timedelta(days=QUERY_WINDOW_DAYS - 1))
        last = min(requested.last, today)
        if first > last:
            return QueryRange(period=requested, outside=True)
        return QueryRange(period=EvidencePeriod(first=first, last=last), outside=False)


def checked_bin_minutes(bin_minutes: int | None) -> int:
    """10 when not given; otherwise one of 5, 10, 15 or 30."""
    if bin_minutes is None:
        return DEFAULT_BIN_MINUTES
    if isinstance(bin_minutes, bool) or bin_minutes not in ALLOWED_BIN_MINUTES:
        raise QueryArgumentRejectedError(
            f"binMinutes must be one of {', '.join(map(str, ALLOWED_BIN_MINUTES))}"
        )
    return bin_minutes


@dataclass(frozen=True, kw_only=True)
class LapsePatternArguments:
    period: PeriodArgument
    label_id: UUID | None = None
    bin_minutes: int | None = None


@dataclass(frozen=True, kw_only=True)
class LapseContextArguments:
    """`entry_target` is a lapse entry target key (a site or a bundleId)."""

    period: PeriodArgument
    label_id: UUID | None = None
    entry_target: str | None = None


@dataclass(frozen=True, kw_only=True)
class UsageArguments:
    period: PeriodArgument


@dataclass(frozen=True, kw_only=True)
class TargetTransitionsArguments:
    period: PeriodArgument


# Told each answer evidence a query keeps.
type EvidenceListener = Callable[[Evidence], None]


def ignore_evidence(evidence: Evidence) -> None:
    pass


@dataclass(kw_only=True)
class QueryLedger:
    """The activity queries of one question: every call counts, rejected ones
    too, and the successful results are kept in the order they ran, each told
    to `on_record` as it is kept."""

    limit: int = DEFAULT_QUERY_LIMIT
    count: int = 0
    on_record: EvidenceListener = ignore_evidence
    _evidence: list[Evidence] = field(default_factory=list, init=False)

    def start_query(self) -> None:
        self.count += 1
        if self.count > self.limit:
            raise QueryLimitExceededError(self.limit)

    def record(self, evidence: Evidence) -> None:
        self._evidence.append(evidence)
        self.on_record(evidence)

    @property
    def evidence(self) -> tuple[Evidence, ...]:
        return tuple(self._evidence)

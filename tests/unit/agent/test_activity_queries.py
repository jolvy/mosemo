"""Period arguments, the 90-date query range, bin widths and the query ledger."""

from datetime import date

import pytest

from mosemo.agent.domain.activity_queries import (
    PeriodArgument,
    PeriodKind,
    QueryArgumentRejectedError,
    QueryLedger,
    QueryLimitExceededError,
    QueryRange,
    checked_bin_minutes,
)
from mosemo.agent.domain.evidence import (
    Evidence,
    EvidencePeriod,
    TargetTransitionsEvidence,
)

WEDNESDAY = date(2026, 11, 11)


def dates(first: date, last: date) -> EvidencePeriod:
    return EvidencePeriod(first=first, last=last)


def test_the_first_period_kind_needs_no_date() -> None:
    first = next(iter(PeriodKind))
    assert first is PeriodKind.TODAY
    assert PeriodArgument(kind=first).dates(today=WEDNESDAY) == dates(
        WEDNESDAY, WEDNESDAY
    )


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        (PeriodKind.TODAY, dates(date(2026, 11, 11), date(2026, 11, 11))),
        (PeriodKind.YESTERDAY, dates(date(2026, 11, 10), date(2026, 11, 10))),
        # AC-9025: a week starts on Monday and this week ends today.
        (PeriodKind.THIS_WEEK, dates(date(2026, 11, 9), date(2026, 11, 11))),
        (PeriodKind.LAST_WEEK, dates(date(2026, 11, 2), date(2026, 11, 8))),
    ],
)
def test_period_kinds_on_a_wednesday(
    kind: PeriodKind, expected: EvidencePeriod
) -> None:
    assert PeriodArgument(kind=kind).dates(today=WEDNESDAY) == expected


def test_the_last_30_days_end_today() -> None:
    """AC-9308: 30 dates including today."""
    argument = PeriodArgument(kind=PeriodKind.LAST_30_DAYS)
    assert argument.dates(today=date(2026, 11, 27)) == dates(
        date(2026, 10, 29), date(2026, 11, 27)
    )


def test_this_week_on_a_monday_is_that_day_alone() -> None:
    monday = date(2026, 11, 9)
    assert PeriodArgument(kind=PeriodKind.THIS_WEEK).dates(today=monday) == dates(
        monday, monday
    )


def test_dates_are_ignored_unless_the_period_is_custom() -> None:
    argument = PeriodArgument(
        kind=PeriodKind.YESTERDAY, start=date(2026, 12, 1), end=date(2026, 1, 1)
    )
    assert argument.dates(today=WEDNESDAY) == dates(
        date(2026, 11, 10), date(2026, 11, 10)
    )


def test_custom_period_uses_its_dates() -> None:
    argument = PeriodArgument(
        kind=PeriodKind.CUSTOM, start=date(2026, 11, 1), end=date(2026, 11, 3)
    )
    assert argument.dates(today=WEDNESDAY) == dates(
        date(2026, 11, 1), date(2026, 11, 3)
    )


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (None, None),
        (date(2026, 11, 1), None),
        (None, date(2026, 11, 1)),
        (date(2026, 11, 2), date(2026, 11, 1)),
    ],
)
def test_custom_period_without_dates_or_ending_first_is_rejected(
    start: date | None, end: date | None
) -> None:
    argument = PeriodArgument(kind=PeriodKind.CUSTOM, start=start, end=end)
    with pytest.raises(QueryArgumentRejectedError):
        argument.dates(today=WEDNESDAY)


def test_query_range_keeps_only_the_last_90_dates() -> None:
    """AC-9019: 08-14 is the 90th date back from 11-11."""
    argument = PeriodArgument(
        kind=PeriodKind.CUSTOM, start=date(2026, 7, 1), end=date(2026, 12, 31)
    )
    assert QueryRange.of(argument, today=WEDNESDAY) == QueryRange(
        period=dates(date(2026, 8, 14), WEDNESDAY), outside=False
    )


def test_query_range_of_a_period_inside_is_that_period() -> None:
    argument = PeriodArgument(kind=PeriodKind.LAST_WEEK)
    assert QueryRange.of(argument, today=WEDNESDAY) == QueryRange(
        period=dates(date(2026, 11, 2), date(2026, 11, 8)), outside=False
    )


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (date(2026, 1, 1), date(2026, 8, 13)),
        (date(2026, 11, 12), date(2026, 11, 20)),
    ],
)
def test_query_range_wholly_outside_reads_nothing(start: date, end: date) -> None:
    argument = PeriodArgument(kind=PeriodKind.CUSTOM, start=start, end=end)
    assert QueryRange.of(argument, today=WEDNESDAY) == QueryRange(
        period=dates(start, end), outside=True
    )


def test_bin_minutes_default_to_ten() -> None:
    assert checked_bin_minutes(None) == 10


@pytest.mark.parametrize("bin_minutes", [5, 10, 15, 30])
def test_allowed_bin_minutes_pass(bin_minutes: int) -> None:
    assert checked_bin_minutes(bin_minutes) == bin_minutes


@pytest.mark.parametrize("bin_minutes", [7, 0, -10, 20, 60, True])
def test_other_bin_minutes_are_rejected(bin_minutes: int) -> None:
    with pytest.raises(QueryArgumentRejectedError, match="binMinutes"):
        checked_bin_minutes(bin_minutes)


def test_ledger_counts_every_query_and_fails_over_its_limit() -> None:
    ledger = QueryLedger(limit=2)
    ledger.start_query()
    ledger.start_query()
    with pytest.raises(QueryLimitExceededError) as raised:
        ledger.start_query()
    assert raised.value.limit == 2
    assert ledger.count == 3


def test_ledger_keeps_recorded_evidence_in_order() -> None:
    first = TargetTransitionsEvidence(period=dates(WEDNESDAY, WEDNESDAY), count=1)
    second = TargetTransitionsEvidence(period=dates(WEDNESDAY, WEDNESDAY), count=2)
    ledger = QueryLedger()
    assert ledger.limit == 12
    ledger.record(first)
    ledger.record(second)
    assert ledger.evidence == (first, second)


def test_ledger_tells_each_recorded_evidence_as_it_is_kept() -> None:
    first = TargetTransitionsEvidence(period=dates(WEDNESDAY, WEDNESDAY), count=1)
    second = TargetTransitionsEvidence(period=dates(WEDNESDAY, WEDNESDAY), count=2)
    told: list[Evidence] = []
    ledger = QueryLedger(on_record=told.append)
    ledger.record(first)
    assert told == [first]
    ledger.start_query()
    ledger.record(second)
    assert told == [first, second]

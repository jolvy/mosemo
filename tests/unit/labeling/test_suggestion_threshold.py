"""The account suggestion threshold: daily evaluation (R12) and strength (R11)."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from mosemo.labeling.domain.proposals import SuggestionStrength
from mosemo.labeling.domain.thresholds import (
    INITIAL_THRESHOLD,
    ReviewedSuggestion,
    SuggestionThreshold,
    account_day,
)
from mosemo.shared.domain.timezones import Timezone

# 2026-09-14 04:00 in Seoul (UTC+9) is 2026-09-13 19:00 UTC.
CREATED = datetime(2026, 9, 13, 20, tzinfo=UTC)
NEXT_DAY = CREATED + timedelta(days=1)
SEOUL = Timezone.ASIA_SEOUL


def threshold(value: float = INITIAL_THRESHOLD) -> SuggestionThreshold:
    made = SuggestionThreshold.start(uuid4(), now=CREATED)
    made.value = value
    return made


def reviewed(
    total: int, misses: int, *, at: datetime = CREATED + timedelta(hours=1)
) -> list[ReviewedSuggestion]:
    return [
        ReviewedSuggestion(correct=index >= misses, reviewed_at=at)
        for index in range(total)
    ]


def evaluated(value: float, sample: list[ReviewedSuggestion]) -> float:
    made = threshold(value)
    made.evaluate(sample, now=NEXT_DAY, timezone=SEOUL)
    return made.value


def test_a_new_threshold_starts_at_seventy_percent_evaluated_now() -> None:
    made = SuggestionThreshold.start(uuid4(), now=CREATED)

    assert made.value == 0.70
    assert made.evaluated_at == CREATED


def test_nineteen_reviews_keep_the_threshold_and_twenty_move_it() -> None:
    assert evaluated(0.70, reviewed(19, 0)) == 0.70
    assert evaluated(0.70, reviewed(20, 0)) == 0.69


@pytest.mark.parametrize(
    ("total", "misses", "expected"),
    [
        (100, 5, 0.70),  # exactly 5%: kept
        (100, 6, 0.73),  # above 5%: raised
        (20, 2, 0.73),  # 10%
        (100, 3, 0.70),  # exactly 3%: kept
        (100, 2, 0.69),  # below 3%: lowered
        (40, 2, 0.70),  # 5% exactly with another sample size
        (21, 1, 0.70),  # 4.76…%: between the two
    ],
)
def test_the_miss_rate_moves_the_threshold_by_one_step(
    total: int, misses: int, expected: float
) -> None:
    assert evaluated(0.70, reviewed(total, misses)) == expected


def test_raising_from_ninety_eight_stops_at_ninety_nine() -> None:
    assert evaluated(0.98, reviewed(20, 20)) == 0.99
    assert evaluated(0.99, reviewed(20, 20)) == 0.99


def test_lowering_does_not_go_below_fifty() -> None:
    assert evaluated(0.50, reviewed(20, 0)) == 0.50
    assert evaluated(0.51, reviewed(20, 0)) == 0.50


def test_only_the_latest_hundred_reviews_count() -> None:
    # The first 100 hold 2 misses; the 5 misses after them are not read.
    sample = reviewed(100, 0)
    sample[:2] = reviewed(2, 2)
    sample += reviewed(5, 5)

    assert evaluated(0.70, sample) == 0.69


def test_the_day_it_is_made_is_not_evaluated() -> None:
    made = threshold()

    assert not made.evaluate(
        reviewed(20, 20), now=CREATED + timedelta(hours=7), timezone=SEOUL
    )
    assert made.value == 0.70
    assert made.evaluated_at == CREATED


def test_a_second_evaluation_on_the_same_day_changes_nothing() -> None:
    made = threshold()
    later_reviews = reviewed(20, 20, at=NEXT_DAY + timedelta(hours=1))

    assert made.evaluate(later_reviews, now=NEXT_DAY, timezone=SEOUL)
    assert not made.evaluate(
        later_reviews, now=NEXT_DAY + timedelta(hours=2), timezone=SEOUL
    )

    assert made.value == 0.73
    assert made.evaluated_at == NEXT_DAY


def test_no_review_changed_since_the_last_evaluation_keeps_the_threshold() -> None:
    made = threshold()

    assert not made.evaluate(reviewed(20, 20, at=CREATED), now=NEXT_DAY, timezone=SEOUL)

    assert made.value == 0.70
    # The evaluation still happened today.
    assert made.evaluated_at == NEXT_DAY


@pytest.mark.parametrize(
    ("timezone", "day_start"),
    [
        (Timezone.ASIA_SEOUL, datetime(2026, 9, 14, 19, tzinfo=UTC)),
        (Timezone.AMERICA_NEW_YORK, datetime(2026, 9, 15, 8, tzinfo=UTC)),
    ],
)
def test_the_account_day_starts_at_four_in_the_account_timezone(
    timezone: Timezone, day_start: datetime
) -> None:
    """AC-2016: 03:59 local belongs to the day before; 04:00 starts the next."""
    made = threshold()
    made.evaluated_at = day_start - timedelta(hours=12)
    before = day_start - timedelta(minutes=1)

    assert account_day(before, timezone) < account_day(day_start, timezone)
    assert not made.is_due(now=before, timezone=timezone)
    assert made.is_due(now=day_start, timezone=timezone)


def test_the_same_moment_is_on_different_days_in_two_timezones() -> None:
    moment = datetime(2026, 9, 14, 19, 30, tzinfo=UTC)

    # 04:30 on the 15th in Seoul, 15:30 on the 14th in New York.
    assert account_day(moment, Timezone.ASIA_SEOUL).day == 15
    assert account_day(moment, Timezone.AMERICA_NEW_YORK).day == 14


def test_a_probability_at_the_threshold_is_strong_and_just_below_is_weak() -> None:
    """AC-2015."""
    made = threshold(0.73)
    label_id = uuid4()

    assert made.strength_of(label_id=label_id, confidence=0.73) is (
        SuggestionStrength.STRONG
    )
    assert made.strength_of(label_id=label_id, confidence=0.7299) is (
        SuggestionStrength.WEAK
    )


def test_an_unclassified_answer_has_no_strength() -> None:
    assert threshold().strength_of(label_id=None, confidence=0.99) is None


def test_a_copied_label_is_strong() -> None:
    assert threshold(0.99).strength_of(label_id=uuid4(), confidence=None) is (
        SuggestionStrength.STRONG
    )

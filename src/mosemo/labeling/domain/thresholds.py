"""The account's suggestion threshold (R11, R12)."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from mosemo.labeling.domain.proposals import SuggestionStrength
from mosemo.shared.domain.aggregates import AggregateRoot
from mosemo.shared.domain.timezones import Timezone

INITIAL_THRESHOLD = 0.70
MIN_THRESHOLD = 0.50
MAX_THRESHOLD = 0.99
# The latest reviewed strong suggestions read for one evaluation, and the
# fewest that are enough to move the threshold.
MAX_REVIEWED_SUGGESTIONS = 100
MIN_REVIEWED_SUGGESTIONS = 20
# Miss rates as percentages: above the first the threshold rises, below the
# second it falls.
RAISE_ABOVE_MISS_PERCENT = 5
LOWER_BELOW_MISS_PERCENT = 3
RAISE_STEP = 0.03
LOWER_STEP = 0.01
# An account's day starts at 04:00 in its timezone.
DAY_START = timedelta(hours=4)


def account_day(moment: datetime, timezone: Timezone) -> date:
    """The account's day of `moment`: its local time minus four hours."""
    return (moment.astimezone(ZoneInfo(timezone.value)) - DAY_START).date()


@dataclass(frozen=True)
class ReviewedSuggestion:
    """A confirmed strong suggestion: whether the confirmation chose the
    suggested label, and when the confirmation last changed."""

    correct: bool
    reviewed_at: datetime


@dataclass(eq=False, repr=False, kw_only=True)
class SuggestionThreshold(AggregateRoot):
    """The probability a label answer needs to be a strong suggestion; one
    per account. It moves at most one step a day, only after new reviews."""

    account_id: UUID
    value: float
    evaluated_at: datetime
    created_at: datetime = field(init=False)
    updated_at: datetime = field(init=False)

    @classmethod
    def start(cls, account_id: UUID, *, now: datetime) -> SuggestionThreshold:
        """A new threshold; the day it is made counts as evaluated."""
        return cls(account_id=account_id, value=INITIAL_THRESHOLD, evaluated_at=now)

    def is_due(self, *, now: datetime, timezone: Timezone) -> bool:
        """Whether `now` is on a later account day than the last evaluation."""
        return account_day(now, timezone) > account_day(self.evaluated_at, timezone)

    def evaluate(
        self,
        reviewed: Sequence[ReviewedSuggestion],
        *,
        now: datetime,
        timezone: Timezone,
    ) -> bool:
        """Evaluate once when due (R12); return whether the value changed.

        `reviewed` are the latest reviewed strong suggestions, most recently
        reviewed first. An evaluation moves `evaluated_at` to `now` even when
        it keeps the value.
        """
        if not self.is_due(now=now, timezone=timezone):
            return False
        sample = reviewed[:MAX_REVIEWED_SUGGESTIONS]
        has_new_review = any(
            suggestion.reviewed_at > self.evaluated_at for suggestion in sample
        )
        self.evaluated_at = now
        if len(sample) < MIN_REVIEWED_SUGGESTIONS or not has_new_review:
            return False
        misses = sum(1 for suggestion in sample if not suggestion.correct)
        if misses * 100 > RAISE_ABOVE_MISS_PERCENT * len(sample):
            value = min(MAX_THRESHOLD, round(self.value + RAISE_STEP, 2))
        elif misses * 100 < LOWER_BELOW_MISS_PERCENT * len(sample):
            value = max(MIN_THRESHOLD, round(self.value - LOWER_STEP, 2))
        else:
            return False
        changed = value != self.value
        self.value = value
        return changed

    def strength_of(
        self, *, label_id: UUID | None, confidence: float | None
    ) -> SuggestionStrength | None:
        """R11: an unclassified answer has no strength; a copied label (no
        probability) is strong; otherwise a label is strong at or above the
        threshold and weak below it."""
        if label_id is None:
            return None
        if confidence is None or confidence >= self.value:
            return SuggestionStrength.STRONG
        return SuggestionStrength.WEAK

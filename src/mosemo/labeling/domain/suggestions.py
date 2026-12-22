"""Values exchanged with the AI label suggester (`application/ports.py`) and
the choice of the confirmations shown to it as examples."""

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from mosemo.labeling.domain.confirmations import ActivityLabelConfirmation
from mosemo.labeling.domain.proposals import SuggestionBasis

PROMPT_VERSION = "v3"
MAX_RELATED_EXAMPLES = 6
MAX_SIMILAR_EXAMPLES = 6
MAX_RECENT_EXAMPLES = 2
# Valid same-activity confirmations, all with one choice, that make a copy (R6).
MIN_REPEATED_SELECTIONS = 3


class SuggestionRateLimitedError(Exception):
    """The suggester answered HTTP 429; not a failed attempt. The message is
    fixed and never holds the key."""


@dataclass(frozen=True)
class LabelCandidate:
    label_id: UUID
    display_name: str


@dataclass(frozen=True)
class PrecedingActivity:
    """An activity observed right before another; `None` is a missing value."""

    app: str | None
    title: str | None


@dataclass(frozen=True)
class ConfirmedExample:
    confirmation_id: UUID
    activity: str
    label_id: UUID | None
    preceding_activities: tuple[PrecedingActivity, ...] = ()


@dataclass(frozen=True)
class LabelCount:
    """How many past decisions chose `label_id`; `None` is unclassified."""

    label_id: UUID | None
    count: int


@dataclass(frozen=True)
class SimilarSearch:
    """A search for similar examples (R8) with the target activity context's
    embedding; without one the search ranks by character overlap only."""

    embedding: Sequence[float] | None


@dataclass(frozen=True)
class SuggestionInput:
    """The `v3` input.

    The app or site was seen before when `same_app_or_site_label_counts` is
    not empty (R5); only then are the counts and related examples used.
    Similar examples (R8) are used only for an unseen app or site.
    `has_similar_candidates` is whether the latest confirmations, before the
    validity check, hold one recorded with its activity context; without one
    there is nothing to search for similar examples.
    """

    activity: str
    labels: tuple[LabelCandidate, ...]
    same_activity_label_counts: tuple[LabelCount, ...] = ()
    same_app_or_site_label_counts: tuple[LabelCount, ...] = ()
    related_examples: tuple[ConfirmedExample, ...] = ()
    similar_examples: tuple[ConfirmedExample, ...] = ()
    recent_examples: tuple[ConfirmedExample, ...] = ()
    preceding_activities: tuple[PrecedingActivity, ...] = ()
    has_similar_candidates: bool = False

    @property
    def seen_app_or_site(self) -> bool:
        return bool(self.same_app_or_site_label_counts)

    @property
    def examples(self) -> tuple[ConfirmedExample, ...]:
        """Every example in the input, related or similar ones first."""
        return self.related_examples + self.similar_examples + self.recent_examples

    @property
    def basis(self) -> SuggestionBasis:
        """`personal` with a confirmed example in the input, else `general`."""
        return SuggestionBasis.PERSONAL if self.examples else SuggestionBasis.GENERAL


@dataclass(frozen=True)
class RepeatedSelection:
    """The choice to propose without the suggester (R6); `label_id` `None` is
    unclassified. `confirmation_ids` are the same-activity confirmations."""

    label_id: UUID | None
    confirmation_ids: tuple[UUID, ...]


@dataclass(frozen=True)
class SuggestionResult:
    """The suggester's answer; `confidence` is the probability of that answer."""

    label_id: UUID | None
    provider: str
    model: str
    prompt_version: str
    input_tokens: int | None
    output_tokens: int | None
    confidence: float


@dataclass(frozen=True)
class ExampleChoice:
    """The confirmations chosen for one input, each list most recent first."""

    same_activity_label_counts: tuple[LabelCount, ...]
    same_app_or_site_label_counts: tuple[LabelCount, ...]
    related: tuple[ActivityLabelConfirmation, ...]
    similar: tuple[ActivityLabelConfirmation, ...]
    recent: tuple[ActivityLabelConfirmation, ...]


def label_counts(
    confirmations: Sequence[ActivityLabelConfirmation],
) -> tuple[LabelCount, ...]:
    """Counts per choice, most first; on a tie the choice whose oldest
    confirmation is older comes first. `confirmations` are most recent first."""
    counts: dict[UUID | None, int] = {}
    for confirmation in reversed(confirmations):
        counts[confirmation.label_id] = counts.get(confirmation.label_id, 0) + 1
    ordered = sorted(counts.items(), key=lambda item: -item[1])
    return tuple(LabelCount(label_id, count) for label_id, count in ordered)


def choose_examples(
    *,
    activity: str,
    same_activity: Sequence[ActivityLabelConfirmation],
    same_app_or_site: Sequence[ActivityLabelConfirmation],
    recent: Sequence[ActivityLabelConfirmation],
    similar: Sequence[ActivityLabelConfirmation] = (),
) -> ExampleChoice:
    """Related (R7), similar (R8) and recent (R9) examples from valid
    confirmations.

    Each range sequence holds the valid confirmations of one range, most
    recent first; `similar` holds the valid similar confirmations, most
    similar first. Related examples and counts are chosen only when the app or
    site was seen before (R5), similar ones only when it was not.
    """
    related: list[ActivityLabelConfirmation] = []
    chosen_similar = () if same_app_or_site else tuple(similar[:MAX_SIMILAR_EXAMPLES])
    if same_app_or_site:
        choices: set[UUID | None] = set()
        for confirmation in same_activity:
            if confirmation.label_id not in choices:
                choices.add(confirmation.label_id)
                related.append(confirmation)
        activities = {activity}
        for confirmation in same_app_or_site:
            if confirmation.activity not in activities:
                activities.add(confirmation.activity)
                related.append(confirmation)
        related = related[:MAX_RELATED_EXAMPLES]
    chosen_ids = {confirmation.id for confirmation in (*related, *chosen_similar)}
    return ExampleChoice(
        same_activity_label_counts=(
            label_counts(same_activity) if same_app_or_site else ()
        ),
        same_app_or_site_label_counts=label_counts(same_app_or_site),
        related=tuple(related),
        similar=chosen_similar,
        recent=tuple(
            confirmation for confirmation in recent if confirmation.id not in chosen_ids
        )[:MAX_RECENT_EXAMPLES],
    )


def repeated_selection(
    same_activity: Sequence[ActivityLabelConfirmation],
) -> RepeatedSelection | None:
    """R6: the one choice of three or more valid same-activity confirmations,
    or `None` when there are fewer or their choices differ."""
    choices = {confirmation.label_id for confirmation in same_activity}
    if len(same_activity) < MIN_REPEATED_SELECTIONS or len(choices) != 1:
        return None
    (label_id,) = choices
    return RepeatedSelection(
        label_id=label_id,
        confirmation_ids=tuple(confirmation.id for confirmation in same_activity),
    )

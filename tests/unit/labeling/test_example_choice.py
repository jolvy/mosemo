"""Choosing the related (R7) and recent (R9) examples from valid confirmations."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from mosemo.labeling.domain.confirmations import ActivityLabelConfirmation
from mosemo.labeling.domain.suggestions import LabelCount, choose_examples

T = datetime(2026, 9, 14, tzinfo=UTC)
TARGET = "app_bundle_id: com.example.editor\nwindow_title: notes"
STUDY = uuid4()
WORK = uuid4()
REST = uuid4()


def confirmation(
    minute: int, label_id: UUID | None, activity: str = TARGET
) -> ActivityLabelConfirmation:
    """A confirmation updated `minute` minutes after `T`."""
    return ActivityLabelConfirmation(
        account_id=uuid4(),
        first_event_id=uuid4(),
        segment_version="v",
        label_id=label_id,
        confirmed_at=T,
        updated_at=T + timedelta(minutes=minute),
        activity=activity,
        place="com.example.editor",
    )


def newest_first(
    *confirmations: ActivityLabelConfirmation,
) -> list[ActivityLabelConfirmation]:
    return sorted(confirmations, key=lambda item: item.updated_at, reverse=True)


def test_same_activity_gives_the_latest_confirmation_of_each_choice() -> None:
    work_new, study, work_old, unclassified = (
        confirmation(9, WORK),
        confirmation(8, STUDY),
        confirmation(7, WORK),
        confirmation(6, None),
    )
    same = [work_new, study, work_old, unclassified]

    choice = choose_examples(
        activity=TARGET, same_activity=same, same_app_or_site=same, recent=[]
    )

    assert choice.related == (work_new, study, unclassified)


def test_same_app_or_site_gives_one_per_other_activity_after_same_activity() -> None:
    same_activity = confirmation(5, WORK)
    other_new = confirmation(9, STUDY, "other")
    other_old = confirmation(8, WORK, "other")
    third = confirmation(7, REST, "third")
    same_place = newest_first(same_activity, other_new, other_old, third)

    choice = choose_examples(
        activity=TARGET,
        same_activity=[same_activity],
        same_app_or_site=same_place,
        recent=[],
    )

    assert choice.related == (same_activity, other_new, third)


def test_same_app_or_site_skips_the_target_activity() -> None:
    target_activity = confirmation(9, STUDY)
    other = confirmation(8, WORK, "other")

    choice = choose_examples(
        activity=TARGET,
        same_activity=[],
        same_app_or_site=[target_activity, other],
        recent=[],
    )

    assert choice.related == (other,)


def test_related_examples_stop_at_six() -> None:
    same_activity = [confirmation(50, STUDY), confirmation(49, None)]
    same_place = [confirmation(40 - index, WORK, f"a{index}") for index in range(10)]

    choice = choose_examples(
        activity=TARGET,
        same_activity=same_activity,
        same_app_or_site=same_place,
        recent=[],
    )

    assert choice.related == (*same_activity, *same_place[:4])


def test_counts_are_most_first_and_ties_put_the_older_oldest_first() -> None:
    # STUDY and WORK have two each; STUDY's oldest (minute 1) is older than
    # WORK's oldest (minute 2), so STUDY comes first.
    same = newest_first(
        confirmation(1, STUDY),
        confirmation(2, WORK),
        confirmation(3, None),
        confirmation(4, WORK),
        confirmation(5, STUDY),
        confirmation(6, REST),
        confirmation(7, REST),
        confirmation(8, REST),
    )

    same_activity = [
        item
        for item in same
        if item.updated_at <= T + timedelta(minutes=5)
        and item.updated_at > T + timedelta(minutes=1)
    ]

    choice = choose_examples(
        activity=TARGET,
        same_activity=same_activity,
        same_app_or_site=same,
        recent=[],
    )

    assert choice.same_app_or_site_label_counts == (
        LabelCount(REST, 3),
        LabelCount(STUDY, 2),
        LabelCount(WORK, 2),
        LabelCount(None, 1),
    )
    # Minutes 2-5 only: unclassified's oldest (3) is older than STUDY's (5).
    assert choice.same_activity_label_counts == (
        LabelCount(WORK, 2),
        LabelCount(None, 1),
        LabelCount(STUDY, 1),
    )


def test_recent_examples_leave_out_related_ones_and_stop_at_two() -> None:
    related = confirmation(9, WORK)
    recent = [
        related,
        confirmation(8, STUDY, "x"),
        confirmation(7, STUDY, "y"),
        confirmation(6, STUDY, "z"),
    ]

    choice = choose_examples(
        activity=TARGET,
        same_activity=[related],
        same_app_or_site=[related],
        recent=recent,
    )

    assert choice.related == (related,)
    assert choice.recent == (recent[1], recent[2])


def test_an_unseen_app_or_site_has_only_recent_examples() -> None:
    same_activity = [confirmation(9, WORK)]
    recent = [confirmation(8, STUDY, "x"), same_activity[0], confirmation(7, None)]

    choice = choose_examples(
        activity=TARGET,
        same_activity=same_activity,
        same_app_or_site=[],
        recent=recent,
    )

    assert choice.related == ()
    assert choice.same_activity_label_counts == ()
    assert choice.same_app_or_site_label_counts == ()
    assert choice.recent == (recent[0], recent[1])

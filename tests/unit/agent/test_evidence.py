"""The 근거 부족 rule and the public JSON form of answer evidence."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any
from uuid import uuid4

import pytest

from mosemo.agent.domain.evidence import (
    AppUsage,
    Composition,
    Distraction,
    Elapsed,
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
    answer_is_insufficient,
    evidence_from_json,
    evidence_to_json,
    is_insufficient,
)

MINUTE = 60_000_000
PERIOD = EvidencePeriod(first=date(2026, 11, 3), last=date(2026, 11, 5))
SITE = Target(kind=TargetKind.SITE, key="youtube.com", display_name="youtube.com")
APP = Target(kind=TargetKind.APP, key="com.example.editor", display_name="Editor")


def composition(*, lapses: int, pending_minutes: int, analysis_minutes: int = 100):
    return Composition(
        analysis_us=analysis_minutes * MINUTE,
        focus_us=(analysis_minutes - pending_minutes) * MINUTE,
        pending_us=pending_minutes * MINUTE,
        lapse_count=lapses,
    )


@pytest.mark.parametrize(
    ("lapses", "pending_minutes", "expected"),
    [
        (4, 0, True),  # AC-9008: fewer than 5 lapses
        (5, 49, False),
        (5, 50, True),  # AC-9009: pending is half of the analysis time
        (30, 80, True),
    ],
)
def test_insufficient_evidence_rule(
    lapses: int, pending_minutes: int, expected: bool
) -> None:
    assert (
        is_insufficient(composition(lapses=lapses, pending_minutes=pending_minutes))
        is expected
    )


def test_no_session_analysis_time_is_insufficient() -> None:
    assert is_insufficient(Composition(lapse_count=9))


def test_empty_lapse_pattern_is_all_zero_and_insufficient() -> None:
    label_id = uuid4()
    pattern = LapsePatternEvidence.empty(PERIOD, label_id=label_id, bin_minutes=10)
    assert pattern.session_count == 0
    assert pattern.composition == Composition()
    assert pattern.insufficient_evidence
    assert pattern.label_id == label_id
    assert [(row.from_minutes, row.to_minutes) for row in pattern.elapsed.bins] == [
        (0, 10),
        (10, 20),
        (20, 30),
        (30, 40),
        (40, 50),
        (50, 60),
        (60, None),
    ]
    assert all(row.count == 0 for row in pattern.elapsed.bins)


def lapse_pattern() -> LapsePatternEvidence:
    return LapsePatternEvidence(
        period=PERIOD,
        label_id=uuid4(),
        session_count=2,
        composition=composition(lapses=5, pending_minutes=10),
        entry_targets=(
            TargetCount(target=SITE, count=4),
            TargetCount(target=None, count=1),
        ),
        distractions=(
            Distraction(target=SITE, entries=4, lapse_us=8 * MINUTE),
            Distraction(target=None, entries=1, lapse_us=MINUTE),
        ),
        previous_focus_targets=(TargetCount(target=APP, count=5),),
        elapsed=Elapsed.empty(30),
        returns=Returns(
            returned_count=3,
            returned_lapse_us=6 * MINUTE,
            unreturned_count=2,
            unreturned_lapse_us=3 * MINUTE,
        ),
        insufficient_evidence=False,
    )


def lapse_context() -> LapseContextEvidence:
    entry = SegmentContext(
        target=SITE,
        host="www.youtube.com",
        window_title=None,
        tab_title="고양이 영상",
        label_id=str(uuid4()),
    )
    previous = SegmentContext(
        target=APP, host=None, window_title="main.py", tab_title=None, label_id=None
    )
    started = datetime(2026, 11, 3, 1, 2, 3, 456789, tzinfo=UTC)
    return LapseContextEvidence(
        period=PERIOD,
        label_id=None,
        entry_target="youtube.com",
        items=(
            LapseContextItem(
                focus_session_id=str(uuid4()),
                started_at=started,
                previous_focus=None,
                entry=entry,
            ),
            LapseContextItem(
                focus_session_id=str(uuid4()),
                started_at=started,
                previous_focus=previous,
                entry=entry,
            ),
        ),
    )


def usage() -> UsageEvidence:
    return UsageEvidence(
        period=PERIOD,
        apps=(
            AppUsage(
                bundle_id="com.example.editor", display_name="Editor", duration_us=5
            ),
        ),
        targets=(TargetUsage(target=SITE, duration_us=3),),
        unknown_app_us=1,
        opaque_us=2,
        observed_us=11,
        browser_without_url_us=4,
    )


ALL_KINDS: list[Evidence] = [
    lapse_pattern(),
    lapse_context(),
    usage(),
    TargetTransitionsEvidence(period=PERIOD, count=7, short_dwell_count=2),
]


@pytest.mark.parametrize("evidence", ALL_KINDS, ids=lambda e: type(e).__name__)
def test_evidence_survives_a_json_round_trip(evidence: Evidence) -> None:
    stored = json.dumps(evidence_to_json(evidence))
    assert evidence_from_json(json.loads(stored)) == evidence


def test_json_has_the_prd_kind_and_period_on_every_item() -> None:
    kinds = [evidence_to_json(evidence) for evidence in ALL_KINDS]
    assert [item["kind"] for item in kinds] == [
        "lapsePattern",
        "lapseContext",
        "usage",
        "targetTransitions",
    ]
    assert all(
        item["period"] == {"from": "2026-11-03", "to": "2026-11-05"} for item in kinds
    )


def test_lapse_pattern_json_field_names() -> None:
    data = evidence_to_json(lapse_pattern())
    assert list(data) == [
        "kind",
        "period",
        "labelId",
        "sessionCount",
        "composition",
        "entryTargets",
        "distractions",
        "previousFocusTargets",
        "elapsed",
        "returns",
        "insufficientEvidence",
    ]
    assert list(data["composition"]) == [
        "analysisUs",
        "focusUs",
        "lapseUs",
        "unclassifiedUs",
        "pendingUs",
        "opaqueUs",
        "unobservedUs",
        "lapseCount",
    ]
    assert data["entryTargets"][0] == {
        "target": {"kind": "site", "key": "youtube.com", "displayName": "youtube.com"},
        "count": 4,
    }
    assert data["entryTargets"][1]["target"] is None
    assert data["elapsed"]["bins"][-1] == {
        "fromMinutes": 60,
        "toMinutes": None,
        "count": 0,
    }


def test_lapse_context_json_uses_public_timestamps() -> None:
    item = evidence_to_json(lapse_context())["items"][0]
    assert item["startedAt"] == "2026-11-03T01:02:03.456789Z"
    assert item["previousFocus"] is None
    assert list(item["entry"]) == [
        "target",
        "host",
        "windowTitle",
        "tabTitle",
        "labelId",
    ]


def test_usage_json_follows_the_daily_stats_usage_fields() -> None:
    data = evidence_to_json(usage())
    assert data["apps"] == [
        {"bundleId": "com.example.editor", "displayName": "Editor", "durationUs": 5}
    ]
    assert list(data)[2:] == [
        "apps",
        "targets",
        "unknownAppUs",
        "opaqueUs",
        "observedUs",
        "browserWithoutUrlUs",
    ]


def test_unknown_kind_is_not_read() -> None:
    with pytest.raises(ValueError, match="unknown evidence kind"):
        evidence_from_json({"kind": "weekdays", "period": {}})


@pytest.mark.parametrize(
    ("evidence", "path"),
    [(lapse_context(), ("items", 0, "entry")), (usage(), ("targets", 0, "target"))],
)
def test_required_nested_objects_must_not_be_null(
    evidence: Evidence, path: tuple[Any, ...]
) -> None:
    data = evidence_to_json(evidence)
    holder: Any = data
    for key in path[:-1]:
        holder = holder[key]
    holder[path[-1]] = None
    with pytest.raises(ValueError, match="needs its"):
        evidence_from_json(data)


def test_an_answer_is_insufficient_when_any_lapse_pattern_is() -> None:
    """AC-9008: other kinds do not count."""
    enough = replace(lapse_pattern(), insufficient_evidence=False)
    lacking = LapsePatternEvidence.empty(PERIOD, label_id=None, bin_minutes=10)
    transitions = TargetTransitionsEvidence(period=PERIOD)

    assert not answer_is_insufficient([])
    assert not answer_is_insufficient([enough, transitions, lapse_context()])
    assert answer_is_insufficient([enough, lacking])
    assert answer_is_insufficient([transitions, lacking])

"""Answer evidence: the results of the activity queries an answer ran, in the
public JSON form of the activity agent PRD 「답변 근거」 (four kinds).

No item holds a URL path or query, nor the app, title or host of an opaque
activity: targets carry kind, key and display name, and a segment carries only
its host and titles.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

ELAPSED_LIMIT_MINUTES = 60
MIN_LAPSES = 5
PENDING_SHARE_PERCENT = 50


@dataclass(frozen=True, kw_only=True)
class EvidencePeriod:
    """The account-timezone dates a query actually read, both included."""

    first: date
    last: date


class TargetKind(StrEnum):
    SITE = "site"
    APP = "app"


@dataclass(frozen=True, kw_only=True)
class Target:
    """A usage target as the analytics API shows it."""

    kind: TargetKind
    key: str
    display_name: str


@dataclass(frozen=True, kw_only=True)
class Composition:
    """Session analysis time composition; `lapse_count` counts focus lapses."""

    analysis_us: int = 0
    focus_us: int = 0
    lapse_us: int = 0
    unclassified_us: int = 0
    pending_us: int = 0
    opaque_us: int = 0
    unobserved_us: int = 0
    lapse_count: int = 0


def is_insufficient(composition: Composition) -> bool:
    """근거 부족: no session analysis time, fewer than 5 focus lapses, or
    pending time of at least half the session analysis time."""
    if composition.analysis_us <= 0 or composition.lapse_count < MIN_LAPSES:
        return True
    return composition.pending_us * 100 >= (
        composition.analysis_us * PENDING_SHARE_PERCENT
    )


@dataclass(frozen=True, kw_only=True)
class TargetCount:
    """`target` None is `앱 미확인` or no target."""

    target: Target | None
    count: int


@dataclass(frozen=True, kw_only=True)
class Distraction:
    target: Target | None
    entries: int
    lapse_us: int


@dataclass(frozen=True, kw_only=True)
class ElapsedBin:
    """`[from_minutes, to_minutes)`; `to_minutes` None is after 60 minutes."""

    from_minutes: int
    to_minutes: int | None
    count: int


@dataclass(frozen=True, kw_only=True)
class Elapsed:
    bin_minutes: int
    bins: tuple[ElapsedBin, ...]

    @staticmethod
    def empty(bin_minutes: int) -> Elapsed:
        """Every bin from 0 to 60 minutes and the one after, each with 0."""
        last = ELAPSED_LIMIT_MINUTES // bin_minutes
        return Elapsed(
            bin_minutes=bin_minutes,
            bins=tuple(
                ElapsedBin(
                    from_minutes=index * bin_minutes,
                    to_minutes=(index + 1) * bin_minutes if index < last else None,
                    count=0,
                )
                for index in range(last + 1)
            ),
        )


@dataclass(frozen=True, kw_only=True)
class Returns:
    returned_count: int = 0
    returned_lapse_us: int = 0
    unreturned_count: int = 0
    unreturned_lapse_us: int = 0


@dataclass(frozen=True, kw_only=True)
class LapsePatternEvidence:
    period: EvidencePeriod
    label_id: UUID | None
    session_count: int
    composition: Composition
    entry_targets: tuple[TargetCount, ...]
    distractions: tuple[Distraction, ...]
    previous_focus_targets: tuple[TargetCount, ...]
    elapsed: Elapsed
    returns: Returns
    insufficient_evidence: bool

    @staticmethod
    def empty(
        period: EvidencePeriod, *, label_id: UUID | None, bin_minutes: int
    ) -> LapsePatternEvidence:
        """No completed session: every count and time 0, and 근거 부족."""
        composition = Composition()
        return LapsePatternEvidence(
            period=period,
            label_id=label_id,
            session_count=0,
            composition=composition,
            entry_targets=(),
            distractions=(),
            previous_focus_targets=(),
            elapsed=Elapsed.empty(bin_minutes),
            returns=Returns(),
            insufficient_evidence=is_insufficient(composition),
        )


@dataclass(frozen=True, kw_only=True)
class SegmentContext:
    """Titles and host are None when not captured or redacted."""

    target: Target | None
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
class LapseContextEvidence:
    period: EvidencePeriod
    label_id: UUID | None
    entry_target: str | None
    items: tuple[LapseContextItem, ...]


@dataclass(frozen=True, kw_only=True)
class AppUsage:
    bundle_id: str
    display_name: str
    duration_us: int


@dataclass(frozen=True, kw_only=True)
class TargetUsage:
    target: Target
    duration_us: int


@dataclass(frozen=True, kw_only=True)
class UsageEvidence:
    period: EvidencePeriod
    apps: tuple[AppUsage, ...] = ()
    targets: tuple[TargetUsage, ...] = ()
    unknown_app_us: int = 0
    opaque_us: int = 0
    observed_us: int = 0
    browser_without_url_us: int = 0


@dataclass(frozen=True, kw_only=True)
class TargetTransitionsEvidence:
    period: EvidencePeriod
    count: int = 0
    short_dwell_count: int = 0


type Evidence = (
    LapsePatternEvidence
    | LapseContextEvidence
    | UsageEvidence
    | TargetTransitionsEvidence
)


def answer_is_insufficient(evidence: Iterable[Evidence]) -> bool:
    """An answer is 근거 부족 when any of its lapse pattern items is."""
    return any(
        isinstance(item, LapsePatternEvidence) and item.insufficient_evidence
        for item in evidence
    )


# -- the public JSON form ------------------------------------------------------


def _period_json(period: EvidencePeriod) -> dict[str, Any]:
    return {"from": period.first.isoformat(), "to": period.last.isoformat()}


def _period(data: Mapping[str, Any]) -> EvidencePeriod:
    return EvidencePeriod(
        first=date.fromisoformat(data["from"]), last=date.fromisoformat(data["to"])
    )


def _target_json(target: Target | None) -> dict[str, Any] | None:
    if target is None:
        return None
    return {
        "kind": target.kind.value,
        "key": target.key,
        "displayName": target.display_name,
    }


def _target(data: Mapping[str, Any] | None) -> Target | None:
    if data is None:
        return None
    return Target(
        kind=TargetKind(data["kind"]), key=data["key"], display_name=data["displayName"]
    )


def _uuid_json(value: UUID | None) -> str | None:
    return str(value) if value is not None else None


def _uuid(value: str | None) -> UUID | None:
    return UUID(value) if value is not None else None


def _timestamp_json(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _composition_json(composition: Composition) -> dict[str, Any]:
    return {
        "analysisUs": composition.analysis_us,
        "focusUs": composition.focus_us,
        "lapseUs": composition.lapse_us,
        "unclassifiedUs": composition.unclassified_us,
        "pendingUs": composition.pending_us,
        "opaqueUs": composition.opaque_us,
        "unobservedUs": composition.unobserved_us,
        "lapseCount": composition.lapse_count,
    }


def _composition(data: Mapping[str, Any]) -> Composition:
    return Composition(
        analysis_us=data["analysisUs"],
        focus_us=data["focusUs"],
        lapse_us=data["lapseUs"],
        unclassified_us=data["unclassifiedUs"],
        pending_us=data["pendingUs"],
        opaque_us=data["opaqueUs"],
        unobserved_us=data["unobservedUs"],
        lapse_count=data["lapseCount"],
    )


def _counts_json(rows: tuple[TargetCount, ...]) -> list[dict[str, Any]]:
    return [{"target": _target_json(row.target), "count": row.count} for row in rows]


def _counts(rows: list[Mapping[str, Any]]) -> tuple[TargetCount, ...]:
    return tuple(
        TargetCount(target=_target(row["target"]), count=row["count"]) for row in rows
    )


def _lapse_pattern_json(evidence: LapsePatternEvidence) -> dict[str, Any]:
    returns = evidence.returns
    return {
        "kind": "lapsePattern",
        "period": _period_json(evidence.period),
        "labelId": _uuid_json(evidence.label_id),
        "sessionCount": evidence.session_count,
        "composition": _composition_json(evidence.composition),
        "entryTargets": _counts_json(evidence.entry_targets),
        "distractions": [
            {
                "target": _target_json(row.target),
                "entries": row.entries,
                "lapseUs": row.lapse_us,
            }
            for row in evidence.distractions
        ],
        "previousFocusTargets": _counts_json(evidence.previous_focus_targets),
        "elapsed": {
            "binMinutes": evidence.elapsed.bin_minutes,
            "bins": [
                {
                    "fromMinutes": row.from_minutes,
                    "toMinutes": row.to_minutes,
                    "count": row.count,
                }
                for row in evidence.elapsed.bins
            ],
        },
        "returns": {
            "returnedCount": returns.returned_count,
            "returnedLapseUs": returns.returned_lapse_us,
            "unreturnedCount": returns.unreturned_count,
            "unreturnedLapseUs": returns.unreturned_lapse_us,
        },
        "insufficientEvidence": evidence.insufficient_evidence,
    }


def _lapse_pattern(data: Mapping[str, Any]) -> LapsePatternEvidence:
    elapsed = data["elapsed"]
    returns = data["returns"]
    return LapsePatternEvidence(
        period=_period(data["period"]),
        label_id=_uuid(data["labelId"]),
        session_count=data["sessionCount"],
        composition=_composition(data["composition"]),
        entry_targets=_counts(data["entryTargets"]),
        distractions=tuple(
            Distraction(
                target=_target(row["target"]),
                entries=row["entries"],
                lapse_us=row["lapseUs"],
            )
            for row in data["distractions"]
        ),
        previous_focus_targets=_counts(data["previousFocusTargets"]),
        elapsed=Elapsed(
            bin_minutes=elapsed["binMinutes"],
            bins=tuple(
                ElapsedBin(
                    from_minutes=row["fromMinutes"],
                    to_minutes=row["toMinutes"],
                    count=row["count"],
                )
                for row in elapsed["bins"]
            ),
        ),
        returns=Returns(
            returned_count=returns["returnedCount"],
            returned_lapse_us=returns["returnedLapseUs"],
            unreturned_count=returns["unreturnedCount"],
            unreturned_lapse_us=returns["unreturnedLapseUs"],
        ),
        insufficient_evidence=data["insufficientEvidence"],
    )


def _segment_json(segment: SegmentContext | None) -> dict[str, Any] | None:
    if segment is None:
        return None
    return {
        "target": _target_json(segment.target),
        "host": segment.host,
        "windowTitle": segment.window_title,
        "tabTitle": segment.tab_title,
        "labelId": segment.label_id,
    }


def _segment(data: Mapping[str, Any] | None) -> SegmentContext | None:
    if data is None:
        return None
    return SegmentContext(
        target=_target(data["target"]),
        host=data["host"],
        window_title=data["windowTitle"],
        tab_title=data["tabTitle"],
        label_id=data["labelId"],
    )


def _lapse_context_json(evidence: LapseContextEvidence) -> dict[str, Any]:
    return {
        "kind": "lapseContext",
        "period": _period_json(evidence.period),
        "labelId": _uuid_json(evidence.label_id),
        "entryTarget": evidence.entry_target,
        "items": [
            {
                "focusSessionId": item.focus_session_id,
                "startedAt": _timestamp_json(item.started_at),
                "previousFocus": _segment_json(item.previous_focus),
                "entry": _segment_json(item.entry),
            }
            for item in evidence.items
        ],
    }


def _lapse_context(data: Mapping[str, Any]) -> LapseContextEvidence:
    items = []
    for row in data["items"]:
        entry = _segment(row["entry"])
        if entry is None:
            raise ValueError("a lapse context item needs its entry segment")
        items.append(
            LapseContextItem(
                focus_session_id=row["focusSessionId"],
                started_at=datetime.fromisoformat(row["startedAt"]),
                previous_focus=_segment(row["previousFocus"]),
                entry=entry,
            )
        )
    return LapseContextEvidence(
        period=_period(data["period"]),
        label_id=_uuid(data["labelId"]),
        entry_target=data["entryTarget"],
        items=tuple(items),
    )


def _usage_json(evidence: UsageEvidence) -> dict[str, Any]:
    return {
        "kind": "usage",
        "period": _period_json(evidence.period),
        "apps": [
            {
                "bundleId": row.bundle_id,
                "displayName": row.display_name,
                "durationUs": row.duration_us,
            }
            for row in evidence.apps
        ],
        "targets": [
            {"target": _target_json(row.target), "durationUs": row.duration_us}
            for row in evidence.targets
        ],
        "unknownAppUs": evidence.unknown_app_us,
        "opaqueUs": evidence.opaque_us,
        "observedUs": evidence.observed_us,
        "browserWithoutUrlUs": evidence.browser_without_url_us,
    }


def _usage(data: Mapping[str, Any]) -> UsageEvidence:
    targets = []
    for row in data["targets"]:
        target = _target(row["target"])
        if target is None:
            raise ValueError("a target usage needs its target")
        targets.append(TargetUsage(target=target, duration_us=row["durationUs"]))
    return UsageEvidence(
        period=_period(data["period"]),
        apps=tuple(
            AppUsage(
                bundle_id=row["bundleId"],
                display_name=row["displayName"],
                duration_us=row["durationUs"],
            )
            for row in data["apps"]
        ),
        targets=tuple(targets),
        unknown_app_us=data["unknownAppUs"],
        opaque_us=data["opaqueUs"],
        observed_us=data["observedUs"],
        browser_without_url_us=data["browserWithoutUrlUs"],
    )


def _transitions_json(evidence: TargetTransitionsEvidence) -> dict[str, Any]:
    return {
        "kind": "targetTransitions",
        "period": _period_json(evidence.period),
        "count": evidence.count,
        "shortDwellCount": evidence.short_dwell_count,
    }


def _transitions(data: Mapping[str, Any]) -> TargetTransitionsEvidence:
    return TargetTransitionsEvidence(
        period=_period(data["period"]),
        count=data["count"],
        short_dwell_count=data["shortDwellCount"],
    )


def evidence_to_json(evidence: Evidence) -> dict[str, Any]:
    """The JSON object of one evidence item, `kind` and `period` first."""
    match evidence:
        case LapsePatternEvidence():
            return _lapse_pattern_json(evidence)
        case LapseContextEvidence():
            return _lapse_context_json(evidence)
        case UsageEvidence():
            return _usage_json(evidence)
        case TargetTransitionsEvidence():
            return _transitions_json(evidence)


_READERS = {
    "lapsePattern": _lapse_pattern,
    "lapseContext": _lapse_context,
    "usage": _usage,
    "targetTransitions": _transitions,
}


def evidence_from_json(data: Mapping[str, Any]) -> Evidence:
    """The evidence item `evidence_to_json` wrote; an unknown `kind` is a
    `ValueError`."""
    reader = _READERS.get(data.get("kind", ""))
    if reader is None:
        raise ValueError(f"unknown evidence kind: {data.get('kind')!r}")
    return reader(data)

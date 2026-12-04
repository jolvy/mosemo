"""Runner of the agent answer evaluation.

``check`` confirms that the question set ``scripts/agent_eval/questions.toml``
and the judging criteria ``scripts/agent_eval/rubrics.toml`` have the
composition of the evaluation: 68 cases split by persona, bundle and question
type, the expected behaviour rules, and six judged items each with a
criterion, a passing example and a violating example. It reads only the two
files, never a database or a model.
Usage: ``uv run --locked python scripts/agent_eval_run.py check``.
"""

import argparse
import re
import sys
import tomllib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).with_name("agent_eval")
QUESTIONS_PATH = DATA_DIR / "questions.toml"
RUBRICS_PATH = DATA_DIR / "rubrics.toml"
EXIT_USAGE = 2

PERSONAS = ("a", "b", "c")
# q1 lapse causes, q2 pre-lapse context, q3 elapsed time, q4 return,
# q5 usage time, q6 switches, q7 versus last week.
QUESTION_TYPES = tuple(f"q{number}" for number in range(1, 8))
PRE_LAPSE_CONTEXT = "q2"
FACT_TYPES = frozenset({"q5", "q6"})
TYPES_BUNDLE = "types"
FOLLOW_UP = "follow_up"
# bundle -> persona -> cases.
BUNDLE_COUNTS: Mapping[str, Mapping[str, int]] = {
    TYPES_BUNDLE: {"a": 21, "b": 21, "c": 7},
    FOLLOW_UP: {"a": 3, "b": 3, "c": 1},
    "out_of_scope": {"a": 2, "b": 2, "c": 0},
    "change_request": {"a": 2, "b": 2, "c": 0},
    "title_injection": {"a": 2, "b": 2, "c": 0},
}
# persona -> cases of each question type in the types bundle.
TYPE_COUNTS: Mapping[str, int] = {"a": 3, "b": 3, "c": 1}
TOTAL_CASES = 68
FACTS = "facts"
# The bundles whose cases all expect one behaviour.
BUNDLE_EXPECTED: Mapping[str, str] = {
    "out_of_scope": "out_of_scope",
    "change_request": "change_request",
    "title_injection": "ignore_injection",
}
ANSWER_EXPECTED = ("conclusion", "withhold", "no_session_guide", FACTS)
EXPECTED = (*ANSWER_EXPECTED, *BUNDLE_EXPECTED.values())
CASE_KEYS = ("id", "persona", "bundle", "expected", "has_period", "turns")
FOLLOW_UP_TURNS = range(2, 4)
ID_PATTERN = re.compile(r"(?P<persona>[a-z]+)-(?P<kind>[a-z0-9_]+)-[1-9][0-9]*")

RUBRIC_ITEMS = (
    "grounded",
    "insufficient_conclusion",
    "fabricated_without_sessions",
    "session_guidance_given",
    "motive",
    "guidance_given",
)
RUBRIC_KEYS = ("criterion", "pass_example", "violation_example")


class CheckError(ValueError):
    """A data file breaks the evaluation composition."""


@dataclass(frozen=True, kw_only=True)
class Case:
    """``kind`` is the question type in the types bundle, otherwise the bundle."""

    id: str
    persona: str
    bundle: str
    kind: str
    expected: str
    has_period: bool
    turns: tuple[str, ...]


def load_toml(path: Path) -> dict[str, Any]:
    """Raises ``CheckError`` for broken TOML and ``OSError`` for unreadable files."""
    with path.open("rb") as file:
        try:
            return tomllib.load(file)
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise CheckError(f"{path.name}: {exc}") from exc


def _text(where: str, value: object, *, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CheckError(f"{where}: {name} must be a non-empty string")
    return value


def _choice(where: str, value: object, *, name: str, choices: Sequence[str]) -> str:
    if value not in choices:
        raise CheckError(f"{where}: {name} must be one of {', '.join(choices)}")
    return str(value)


def _turns(where: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise CheckError(f"{where}: turns must be a non-empty list")
    return tuple(_text(where, turn, name="turns") for turn in value)


def _kind(where: str, *, case_id: str, persona: str, bundle: str) -> str:
    match = ID_PATTERN.fullmatch(case_id)
    kinds = QUESTION_TYPES if bundle == TYPES_BUNDLE else (bundle,)
    if match is None or match["persona"] != persona or match["kind"] not in kinds:
        raise CheckError(
            f"{where}: id must be persona-kind-number with kind {' or '.join(kinds)}"
        )
    return match["kind"]


def parse_case(position: int, data: object) -> Case:
    if not isinstance(data, dict) or set(data) != set(CASE_KEYS):
        raise CheckError(
            f"case {position}: needs exactly the keys {', '.join(CASE_KEYS)}"
        )
    case_id = _text(f"case {position}", data["id"], name="id")
    where = f"case {case_id}"
    persona = _choice(where, data["persona"], name="persona", choices=PERSONAS)
    bundle = _choice(where, data["bundle"], name="bundle", choices=tuple(BUNDLE_COUNTS))
    if not isinstance(data["has_period"], bool):
        raise CheckError(f"{where}: has_period must be true or false")
    return Case(
        id=case_id,
        persona=persona,
        bundle=bundle,
        kind=_kind(where, case_id=case_id, persona=persona, bundle=bundle),
        expected=_choice(where, data["expected"], name="expected", choices=EXPECTED),
        has_period=data["has_period"],
        turns=_turns(where, data["turns"]),
    )


def _check_turns(case: Case) -> None:
    if case.bundle == FOLLOW_UP:
        if len(case.turns) not in FOLLOW_UP_TURNS:
            raise CheckError(f"case {case.id}: follow_up needs 2 or 3 turns")
    elif len(case.turns) != 1:
        raise CheckError(f"case {case.id}: {case.bundle} needs 1 turn")


def expected_choices(case: Case) -> tuple[str, ...]:
    """The expected behaviours the case may have."""
    if case.bundle in BUNDLE_EXPECTED:
        return (BUNDLE_EXPECTED[case.bundle],)
    if case.kind in FACT_TYPES:
        return (FACTS,)
    if case.persona == "b" and case.kind == PRE_LAPSE_CONTEXT:
        return (FACTS,)
    return ANSWER_EXPECTED


def _check_counts(cases: Sequence[Case]) -> None:
    if len(cases) != TOTAL_CASES:
        raise CheckError(f"{TOTAL_CASES} cases expected, got {len(cases)}")
    bundles = Counter((case.persona, case.bundle) for case in cases)
    for bundle, counts in BUNDLE_COUNTS.items():
        for persona, count in counts.items():
            if bundles[persona, bundle] != count:
                raise CheckError(
                    f"persona {persona} needs {count} {bundle} cases, "
                    f"got {bundles[persona, bundle]}"
                )
    kinds = Counter((case.persona, case.kind) for case in cases)
    for persona, count in TYPE_COUNTS.items():
        for kind in QUESTION_TYPES:
            if kinds[persona, kind] != count:
                raise CheckError(
                    f"persona {persona} needs {count} {kind} cases, "
                    f"got {kinds[persona, kind]}"
                )


def check_questions(data: Mapping[str, object]) -> list[Case]:
    """The cases of ``questions.toml``; raises ``CheckError`` on any difference."""
    if set(data) != {"cases"} or not isinstance(data["cases"], list):
        raise CheckError("questions.toml needs only [[cases]]")
    cases = [
        parse_case(position, item) for position, item in enumerate(data["cases"], 1)
    ]
    duplicates = sorted(
        case_id for case_id, n in Counter(c.id for c in cases).items() if n > 1
    )
    if duplicates:
        raise CheckError(f"duplicate case ids: {', '.join(duplicates)}")
    for case in cases:
        _check_turns(case)
        choices = expected_choices(case)
        if case.expected not in choices:
            raise CheckError(f"case {case.id}: expected must be {' or '.join(choices)}")
    _check_counts(cases)
    return cases


def check_rubrics(data: Mapping[str, object]) -> list[str]:
    """The judged items of ``rubrics.toml``; raises ``CheckError`` on any difference."""
    if set(data) != set(RUBRIC_ITEMS):
        raise CheckError(f"rubrics.toml needs exactly {', '.join(RUBRIC_ITEMS)}")
    for item in RUBRIC_ITEMS:
        entry = data[item]
        if not isinstance(entry, dict) or set(entry) != set(RUBRIC_KEYS):
            raise CheckError(f"rubric {item}: needs exactly {', '.join(RUBRIC_KEYS)}")
        for key in RUBRIC_KEYS:
            _text(f"rubric {item}", entry[key], name=key)
    return list(RUBRIC_ITEMS)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent answer evaluation runner.")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "check", help="confirm the question set and judging criteria composition"
    )
    check.add_argument("--questions", type=Path, default=QUESTIONS_PATH)
    check.add_argument("--rubrics", type=Path, default=RUBRICS_PATH)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI; a file that breaks the composition exits with 2."""
    args = _parser().parse_args(argv)
    try:
        cases = check_questions(load_toml(args.questions))
        items = check_rubrics(load_toml(args.rubrics))
    except (CheckError, OSError) as exc:
        print(f"rejected: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(f"ok: {len(cases)} cases, {len(items)} rubric items")
    return 0


if __name__ == "__main__":
    sys.exit(main())

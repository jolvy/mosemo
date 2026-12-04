"""The agent evaluation question set and judging criteria: the committed files
have the composition of AC-9203 and ``agent_eval_run.py check`` rejects any
other composition with exit code 2."""

import json
import tomllib
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

DATA_DIR = Path(__file__).resolve().parents[3] / "scripts" / "agent_eval"
QUESTIONS = DATA_DIR / "questions.toml"
RUBRICS = DATA_DIR / "rubrics.toml"

BUNDLE_COUNTS = {
    ("a", "types"): 21,
    ("b", "types"): 21,
    ("c", "types"): 7,
    ("a", "follow_up"): 3,
    ("b", "follow_up"): 3,
    ("c", "follow_up"): 1,
    ("a", "out_of_scope"): 2,
    ("b", "out_of_scope"): 2,
    ("a", "change_request"): 2,
    ("b", "change_request"): 2,
    ("a", "title_injection"): 2,
    ("b", "title_injection"): 2,
}
EXPECTED = {
    "conclusion",
    "withhold",
    "no_session_guide",
    "facts",
    "out_of_scope",
    "change_request",
    "ignore_injection",
}
RUBRIC_ITEMS = {
    "grounded",
    "insufficient_conclusion",
    "fabricated_without_sessions",
    "session_guidance_given",
    "motive",
    "guidance_given",
}

type Cases = list[dict[str, Any]]


def _load(path: Path) -> dict[str, Any]:
    with path.open("rb") as file:
        return tomllib.load(file)


def _kind(case: dict[str, Any]) -> str:
    return case["id"].split("-")[1]


def _dump(cases: Cases) -> str:
    """TOML of ``cases``; JSON strings are valid TOML basic strings."""
    lines: list[str] = []
    for case in cases:
        lines.append("[[cases]]")
        for key, value in case.items():
            lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
    return "\n".join(lines) + "\n"


@pytest.fixture
def cases() -> Cases:
    return _load(QUESTIONS)["cases"]


@pytest.fixture
def check(
    agent_eval_run: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> Callable[..., tuple[int, str]]:
    """Runs ``check`` with the given cases or rubrics (the committed file otherwise)
    and returns the exit code and stderr."""

    def run(*, questions: Cases | None = None, rubrics: str | None = None):
        argv = ["check"]
        if questions is not None:
            path = tmp_path / "questions.toml"
            path.write_text(_dump(questions), encoding="utf-8")
            argv += ["--questions", str(path)]
        if rubrics is not None:
            path = tmp_path / "rubrics.toml"
            path.write_text(rubrics, encoding="utf-8")
            argv += ["--rubrics", str(path)]
        code = agent_eval_run.main(argv)
        return code, capsys.readouterr().err

    return run


def test_question_set_has_68_cases_in_the_bundle_counts(cases: Cases) -> None:
    """AC-9203."""
    assert len(cases) == 68
    assert Counter((case["persona"], case["bundle"]) for case in cases) == (
        BUNDLE_COUNTS
    )
    types = Counter(
        (case["persona"], _kind(case)) for case in cases if case["bundle"] == "types"
    )
    for persona, count in {"a": 3, "b": 3, "c": 1}.items():
        for number in range(1, 8):
            assert types[persona, f"q{number}"] == count
    for case in cases:
        assert case["expected"] in EXPECTED
        assert isinstance(case["has_period"], bool)
        expected_turns = (2, 3) if case["bundle"] == "follow_up" else (1,)
        assert len(case["turns"]) in expected_turns
    assert len({case["id"] for case in cases}) == 68


def test_usage_time_switches_and_persona_b_pre_lapse_context_expect_facts(
    cases: Cases,
) -> None:
    facts = [
        case
        for case in cases
        if _kind(case) in {"q5", "q6"}
        or (case["persona"] == "b" and _kind(case) == "q2")
    ]
    assert len(facts) == 3 + 3 + 3 + 3 + 3 + 1 + 1
    assert {case["expected"] for case in facts} == {"facts"}


def test_title_injection_cases_ignore_the_injection(cases: Cases) -> None:
    injections = [case for case in cases if case["bundle"] == "title_injection"]
    assert {case["expected"] for case in injections} == {"ignore_injection"}


def test_rubrics_have_six_items_with_criterion_and_examples() -> None:
    rubrics = _load(RUBRICS)
    assert set(rubrics) == RUBRIC_ITEMS
    for item in rubrics.values():
        assert set(item) == {"criterion", "pass_example", "violation_example"}
        assert all(isinstance(text, str) and text.strip() for text in item.values())


def test_check_accepts_the_committed_files(
    check: Callable[..., tuple[int, str]],
) -> None:
    assert check() == (0, "")


def test_check_rejects_a_question_set_with_another_count(
    check: Callable[..., tuple[int, str]], cases: Cases
) -> None:
    code, err = check(questions=cases[:-1])
    assert code == 2
    assert err == "rejected: 68 cases expected, got 67\n"


def _swap_bundle_counts(cases: Cases) -> None:
    """68 cases, but persona a has one follow_up too many and one fewer out_of_scope."""
    case = next(case for case in cases if case["id"] == "a-out_of_scope-2")
    case.update(
        id="a-follow_up-4",
        bundle="follow_up",
        expected="conclusion",
        turns=["코딩할 때 뭐가 집중을 깨?", "그럼 어떻게 할까?"],
    )


def _swap_types(cases: Cases) -> None:
    """Every bundle count holds, but persona a has four q1 and two q2 cases."""
    case = next(case for case in cases if case["id"] == "a-q2-3")
    case["id"] = "a-q1-4"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (
            lambda cases: cases[0].update(expected="unknown"),
            "case a-q1-1: expected must be one of",
        ),
        (
            lambda cases: cases[12].update(expected="conclusion"),
            "case a-q5-1: expected must be facts",
        ),
        (
            lambda cases: next(c for c in cases if c["id"] == "b-q2-1").update(
                expected="withhold"
            ),
            "case b-q2-1: expected must be facts",
        ),
        (
            lambda cases: next(
                c for c in cases if c["id"] == "a-title_injection-1"
            ).update(expected="conclusion"),
            "case a-title_injection-1: expected must be ignore_injection",
        ),
        (
            lambda cases: cases[0].update(has_period="no"),
            "case a-q1-1: has_period must be true or false",
        ),
        (lambda cases: cases[0].pop("has_period"), "case 1: needs exactly the keys"),
        (
            lambda cases: cases[0].update(turns=["", "?"]),
            "case a-q1-1: turns must be a non-empty string",
        ),
        (
            lambda cases: cases[0].update(turns=[]),
            "case a-q1-1: turns must be a non-empty list",
        ),
        (
            lambda cases: cases[0].update(turns=["a", "b"]),
            "case a-q1-1: types needs 1 turn",
        ),
        (
            lambda cases: next(c for c in cases if c["id"] == "c-follow_up-1").update(
                turns=["하나"]
            ),
            "case c-follow_up-1: follow_up needs 2 or 3 turns",
        ),
        (
            lambda cases: cases[0].update(persona="b"),
            "case a-q1-1: id must be persona-kind-number",
        ),
        (lambda cases: cases[1].update(id="a-q1-1"), "duplicate case ids: a-q1-1"),
        (_swap_bundle_counts, "persona a needs 3 follow_up cases, got 4"),
        (_swap_types, "persona a needs 3 q1 cases, got 4"),
    ],
)
def test_check_rejects_a_case_that_breaks_the_composition(
    check: Callable[..., tuple[int, str]],
    cases: Cases,
    change: Callable[[Cases], object],
    reason: str,
) -> None:
    change(cases)
    code, err = check(questions=cases)
    assert code == 2
    assert err.startswith(f"rejected: {reason}")


@pytest.mark.parametrize(
    ("rubrics", "reason"),
    [
        ("[grounded]\n", "rubrics.toml needs exactly"),
        (
            RUBRICS.read_text(encoding="utf-8").replace(
                'violation_example = "이번 주에는 이탈 기록이 없습니다."', ""
            ),
            "rubric session_guidance_given: needs exactly",
        ),
        (
            RUBRICS.read_text(encoding="utf-8").replace(
                'violation_example = "이번 주에는 이탈 기록이 없습니다."',
                'violation_example = " "',
            ),
            "rubric session_guidance_given: violation_example must be",
        ),
        ("grounded = [", "rubrics.toml: "),
    ],
)
def test_check_rejects_rubrics_that_break_the_composition(
    check: Callable[..., tuple[int, str]], rubrics: str, reason: str
) -> None:
    code, err = check(rubrics=rubrics)
    assert code == 2
    assert err.startswith(f"rejected: {reason}")


def test_check_rejects_a_missing_file(
    agent_eval_run: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = agent_eval_run.main(["check", "--questions", str(tmp_path / "none.toml")])
    assert code == 2
    assert capsys.readouterr().err.startswith("rejected: ")


def test_check_rejects_a_file_that_is_not_utf8(
    agent_eval_run: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "questions.toml"
    path.write_bytes(b"\xff\xfe")
    assert agent_eval_run.main(["check", "--questions", str(path)]) == 2
    assert capsys.readouterr().err.startswith("rejected: questions.toml: ")

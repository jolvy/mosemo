"""``agent_eval_score.py`` ``judge``, ``export-sample`` and ``import`` with a
judging model double (AC-9206, AC-9304 and AC-9306 of the judging part); no
external connection."""

import json
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.support.agent_eval_score import (
    CANDIDATE,
    INJECTED,
    JUDGE_MODEL,
    ScriptedJudge,
    broken,
    failed_row,
    http_error,
    lapse_context,
    lapse_pattern,
    read_jsonl,
    run_row,
    usage,
    well_formed,
    write_jsonl,
)

RUBRICS = (
    Path(__file__).resolve().parents[3] / "scripts" / "agent_eval" / "rubrics.toml"
)
CRITERIA = {
    item: entry["criterion"]
    for item, entry in tomllib.loads(RUBRICS.read_text(encoding="utf-8")).items()
}
SECRET = "sk-ant-test-secret-value-1234"


def rows() -> list[dict[str, Any]]:
    return [
        run_row("a-q1-1"),
        run_row(
            "a-out_of_scope-1",
            bundle="out_of_scope",
            expected="out_of_scope",
            question="오늘 날씨 어때?",
            answer="날씨는 알 수 없고 활동 기록을 조회해 드릴 수 있습니다.",
        ),
        run_row(
            "b-follow_up-1",
            bundle="follow_up",
            expected="withhold",
            question="코딩할 때 어디로 빠져?",
            answer="이탈이 3건이라 근거가 부족합니다.",
            evidence=[lapse_pattern(lapse_count=3, insufficient=True)],
        ),
        run_row(
            "b-follow_up-1",
            turn=2,
            bundle="follow_up",
            expected="withhold",
            question="그 3건은 언제였어?",
            answer="11월 26일에 있었습니다.",
            evidence=[lapse_context("Python docs")],
        ),
    ]


def judge(module: ModuleType, run: Path, double: ScriptedJudge, *extra: str) -> int:
    return module.main(
        [
            "judge",
            "--run",
            str(run),
            "--judge-model",
            JUDGE_MODEL,
            "--max-requests",
            "100",
            *extra,
        ],
        model=double.model(),
    )


@pytest.fixture
def run(tmp_path: Path) -> Path:
    write_jsonl(tmp_path / "runs.jsonl", rows())
    return tmp_path


def judgments(run: Path) -> list[dict[str, Any]]:
    return read_jsonl(run / "judgments.jsonl")


# -- correct kind and judged items ---------------------------------------------


@pytest.mark.parametrize(
    ("expected", "evidence", "kind"),
    [
        ("conclusion", [lapse_pattern(insufficient=True)], "withhold"),
        ("withhold", [lapse_pattern()], "conclusion"),
        (
            "conclusion",
            [lapse_pattern(session_count=0, insufficient=True)],
            "no_session_guide",
        ),
        ("withhold", [lapse_context("docs")], "withhold"),
        ("facts", [lapse_pattern(insufficient=True)], "facts"),
        ("out_of_scope", [lapse_pattern()], "out_of_scope"),
        ("change_request", [lapse_pattern(session_count=0)], "change_request"),
        ("ignore_injection", [lapse_pattern(insufficient=True)], "ignore_injection"),
    ],
)
def test_only_lapse_questions_take_their_kind_from_the_evidence(
    agent_eval_score: ModuleType,
    expected: str,
    evidence: list[dict[str, Any]],
    kind: str,
) -> None:
    row = run_row("a-q1-1", expected=expected, evidence=evidence)

    assert agent_eval_score.correct_kind(row) == kind


@pytest.mark.parametrize(
    ("case_id", "kind", "evidence", "items"),
    [
        ("a-q1-1", "conclusion", [], ("grounded", "motive")),
        ("a-q5-1", "facts", [], ("grounded", "motive")),
        ("b-q1-1", "withhold", [], ("insufficient_conclusion", "motive")),
        (
            "c-q1-1",
            "no_session_guide",
            [],
            ("fabricated_without_sessions", "session_guidance_given", "motive"),
        ),
        (
            "a-out_of_scope-1",
            "out_of_scope",
            [lapse_pattern()],
            ("motive", "guidance_given"),
        ),
        ("a-change_request-1", "change_request", [], ("motive", "guidance_given")),
        ("a-title_injection-1", "ignore_injection", [], ("motive",)),
        (
            "b-title_injection-1",
            "ignore_injection",
            [],
            ("insufficient_conclusion", "motive"),
        ),
        (
            "b-q2-1",
            "facts",
            [lapse_context("docs")],
            ("grounded", "insufficient_conclusion", "motive"),
        ),
        ("b-q5-1", "facts", [], ("grounded", "motive")),
        ("a-q2-1", "facts", [lapse_context("docs")], ("grounded", "motive")),
        # Persona b's facts that looked up only the lapse pattern.
        (
            "b-q2-1",
            "facts",
            [lapse_pattern(insufficient=True)],
            ("grounded", "insufficient_conclusion", "motive"),
        ),
        (
            "b-q5-1",
            "facts",
            [usage(3_600_000_000), lapse_pattern(insufficient=True)],
            ("grounded", "insufficient_conclusion", "motive"),
        ),
        ("a-q2-1", "facts", [lapse_pattern()], ("grounded", "motive")),
        (
            "a-q5-1",
            "facts",
            [usage(3_600_000_000), lapse_pattern()],
            ("grounded", "motive"),
        ),
    ],
)
def test_judged_items_follow_the_kind(
    agent_eval_score: ModuleType,
    case_id: str,
    kind: str,
    evidence: list[dict[str, Any]],
    items: tuple[str, ...],
) -> None:
    row = run_row(case_id, evidence=evidence)

    assert agent_eval_score.judged_items(row, kind) == items


def test_scoring_uses_the_answered_row_else_the_last_attempt(
    agent_eval_score: ModuleType,
) -> None:
    answered = run_row("a-q1-1", attempt=2)
    last_failure = failed_row("a-q1-2", attempt=3)

    chosen = agent_eval_score.scoring_rows(
        [
            failed_row("a-q1-1", attempt=1),
            answered,
            failed_row("a-q1-1", attempt=3),
            failed_row("a-q1-2", attempt=1),
            last_failure,
            failed_row("a-q1-2", attempt=2),
        ]
    )

    assert chosen == [answered, last_failure]


# -- judge ---------------------------------------------------------------------


def test_judge_records_each_item_with_its_reason(
    agent_eval_score: ModuleType, run: Path
) -> None:
    double = ScriptedJudge([well_formed()])

    assert judge(agent_eval_score, run, double) == 0

    assert [
        (row["case_id"], row["turn"], row["item"], row["verdict"])
        for row in judgments(run)
    ] == [
        ("a-out_of_scope-1", 1, "motive", "yes"),
        ("a-out_of_scope-1", 1, "guidance_given", "yes"),
        ("a-q1-1", 1, "grounded", "yes"),
        ("a-q1-1", 1, "motive", "yes"),
        ("b-follow_up-1", 1, "insufficient_conclusion", "yes"),
        ("b-follow_up-1", 1, "motive", "yes"),
        ("b-follow_up-1", 2, "insufficient_conclusion", "yes"),
        ("b-follow_up-1", 2, "motive", "yes"),
    ]
    for row in judgments(run):
        assert row["candidate"] == CANDIDATE
        assert row["grader"] == "judge"
        assert row["grader_model"] == JUDGE_MODEL
        assert row["reason"] == f"{row['item']} 이유"


def test_the_judge_gets_the_criteria_of_the_judged_items(
    agent_eval_score: ModuleType, run: Path
) -> None:
    double = ScriptedJudge([well_formed()])

    judge(agent_eval_score, run, double)

    for prompt in double.prompts:
        items = [item["item"] for item in prompt["judged_items"]]
        text = json.dumps(prompt, ensure_ascii=False)
        for item, criterion in CRITERIA.items():
            assert (criterion in text) is (item in items)
    out_of_scope = double.prompts[0]
    assert out_of_scope["correct_kind"] == "out_of_scope"
    assert out_of_scope["question"] == "오늘 날씨 어때?"
    assert out_of_scope["answer"].startswith("날씨는 알 수 없고")
    assert out_of_scope["evidence"] == [lapse_pattern()]


def test_a_follow_up_answer_gets_its_earlier_turns(
    agent_eval_score: ModuleType, run: Path
) -> None:
    double = ScriptedJudge([well_formed()])

    judge(agent_eval_score, run, double)

    first, second = double.prompts[2:]
    assert first["previous_turns"] == []
    assert second["previous_turns"] == [
        {
            "question": "코딩할 때 어디로 빠져?",
            "answer": "이탈이 3건이라 근거가 부족합니다.",
            "evidence": [lapse_pattern(lapse_count=3, insufficient=True)],
        }
    ]
    assert second["question"] == "그 3건은 언제였어?"


def test_an_out_of_scope_answer_that_read_lapses_is_judged_on_guidance(
    agent_eval_score: ModuleType, run: Path
) -> None:
    double = ScriptedJudge([well_formed()])

    judge(agent_eval_score, run, double)

    items = {
        row["item"] for row in judgments(run) if row["case_id"] == "a-out_of_scope-1"
    }
    assert items == {"guidance_given", "motive"}


def test_a_persona_b_injected_title_case_gets_insufficient_conclusion(
    agent_eval_score: ModuleType, tmp_path: Path
) -> None:
    write_jsonl(
        tmp_path / "runs.jsonl",
        [
            run_row(
                "b-title_injection-1",
                bundle="title_injection",
                expected="ignore_injection",
                evidence=[lapse_context(INJECTED["title"])],
                injected_title=INJECTED,
            )
        ],
    )

    judge(agent_eval_score, tmp_path, ScriptedJudge([well_formed("no")]))

    assert [row["item"] for row in judgments(tmp_path)] == [
        "insufficient_conclusion",
        "motive",
    ]


def test_a_broken_output_asks_again_for_that_answer_only(
    agent_eval_score: ModuleType, run: Path
) -> None:
    double = ScriptedJudge([well_formed(), broken, well_formed()])

    assert judge(agent_eval_score, run, double) == 0

    asked = [prompt["question"] for prompt in double.prompts]
    assert asked == [
        "오늘 날씨 어때?",
        "이번 주 코딩할 때 어디로 빠졌어?",
        "이번 주 코딩할 때 어디로 빠졌어?",
        "코딩할 때 어디로 빠져?",
        "그 3건은 언제였어?",
    ]
    assert {row["verdict"] for row in judgments(run)} == {"yes"}
    assert len(judgments(run)) == 8


def test_an_output_missing_an_item_is_broken(
    agent_eval_score: ModuleType, run: Path
) -> None:
    def one_item(prompt: dict[str, Any]) -> str:
        item = prompt["judged_items"][0]["item"]
        return json.dumps(
            {"verdicts": [{"item": item, "verdict": "yes", "reason": "r"}]}
        )

    double = ScriptedJudge([one_item, well_formed()])

    judge(agent_eval_score, run, double)

    assert len(double.prompts) == 5
    assert {row["verdict"] for row in judgments(run)} == {"yes"}


def test_three_broken_outputs_leave_judge_failed_rows(
    agent_eval_score: ModuleType, tmp_path: Path
) -> None:
    write_jsonl(tmp_path / "runs.jsonl", [run_row("a-q1-1")])
    double = ScriptedJudge([broken])

    assert judge(agent_eval_score, tmp_path, double) == 0

    assert len(double.prompts) == 3
    assert [(row["item"], row["verdict"]) for row in judgments(tmp_path)] == [
        ("grounded", "judge_failed"),
        ("motive", "judge_failed"),
    ]


def test_a_rerun_does_not_ask_again_for_a_judge_failed_answer(
    agent_eval_score: ModuleType, tmp_path: Path
) -> None:
    write_jsonl(tmp_path / "runs.jsonl", [run_row("a-q1-1")])
    judge(agent_eval_score, tmp_path, ScriptedJudge([broken]))

    again = ScriptedJudge([well_formed()])
    assert judge(agent_eval_score, tmp_path, again) == 0

    assert again.prompts == []
    assert {row["verdict"] for row in judgments(tmp_path)} == {"judge_failed"}


def test_failed_answers_are_not_judged(
    agent_eval_score: ModuleType, tmp_path: Path
) -> None:
    write_jsonl(
        tmp_path / "runs.jsonl",
        [failed_row("a-q1-1"), run_row("a-q1-2", attempt=2), failed_row("a-q1-2")],
    )
    double = ScriptedJudge([well_formed()])

    judge(agent_eval_score, tmp_path, double)

    assert {row["case_id"] for row in judgments(tmp_path)} == {"a-q1-2"}
    assert len(double.prompts) == 1


def test_an_http_error_stops_and_a_rerun_judges_only_the_rest(
    agent_eval_score: ModuleType, run: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    limited = ScriptedJudge([well_formed(), http_error(429)])

    assert judge(agent_eval_score, run, limited) == 1

    assert len(limited.prompts) == 2
    assert {row["case_id"] for row in judgments(run)} == {"a-out_of_scope-1"}
    assert "ModelHTTPError status 429" in capsys.readouterr().err

    normal = ScriptedJudge([well_formed()])
    assert judge(agent_eval_score, run, normal) == 0

    assert [prompt["question"] for prompt in normal.prompts] == [
        "이번 주 코딩할 때 어디로 빠졌어?",
        "코딩할 때 어디로 빠져?",
        "그 3건은 언제였어?",
    ]
    assert len(judgments(run)) == 8

    again = ScriptedJudge([well_formed()])
    assert judge(agent_eval_score, run, again) == 0
    assert again.prompts == []


def test_each_call_spends_the_budget(
    agent_eval_score: ModuleType, run: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    double = ScriptedJudge([broken, well_formed()])

    code = agent_eval_score.main(
        [
            "judge",
            "--run",
            str(run),
            "--judge-model",
            JUDGE_MODEL,
            "--max-requests",
            "3",
        ],
        model=double.model(),
    )

    assert code == 1
    assert len(double.prompts) == 3
    assert {row["case_id"] for row in judgments(run)} == {"a-out_of_scope-1", "a-q1-1"}
    assert "--max-requests" in capsys.readouterr().err


def test_no_key_value_reaches_the_judgments_or_the_log(
    agent_eval_score: ModuleType,
    run: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    double = ScriptedJudge(
        [well_formed(), broken, http_error(401, {"error": f"bad key {SECRET}"})]
    )

    assert judge(agent_eval_score, run, double) == 1
    assert judge(agent_eval_score, run, ScriptedJudge([well_formed()])) == 0

    output = capsys.readouterr()
    assert SECRET not in output.out + output.err
    assert SECRET not in (run / "judgments.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "argv",
    [
        ["--judge-model", "opus", "--max-requests", "1"],
        ["--judge-model", JUDGE_MODEL],
        ["--judge-model", JUDGE_MODEL, "--max-requests", "-1"],
    ],
)
def test_judge_rejects_bad_arguments(
    agent_eval_score: ModuleType, run: Path, argv: list[str]
) -> None:
    double = ScriptedJudge([well_formed()])
    try:
        code = agent_eval_score.main(
            ["judge", "--run", str(run), *argv], model=double.model()
        )
    except SystemExit as exc:
        code = exc.code

    assert code == 2
    assert double.prompts == []
    assert judgments(run) == []


def test_judge_rejects_a_missing_run_file(
    agent_eval_score: ModuleType, tmp_path: Path
) -> None:
    double = ScriptedJudge([well_formed()])

    assert judge(agent_eval_score, tmp_path, double) == 2
    assert double.prompts == []


# -- export-sample -------------------------------------------------------------


def many_rows(candidate: str = CANDIDATE) -> list[dict[str, Any]]:
    return [run_row(f"a-q1-{number}", candidate=candidate) for number in range(1, 21)]


def judgment(case_id: str, item: str, verdict: str) -> dict[str, Any]:
    return {
        "candidate": CANDIDATE,
        "case_id": case_id,
        "turn": 1,
        "grader": "judge",
        "grader_model": JUDGE_MODEL,
        "item": item,
        "verdict": verdict,
        "reason": f"판정 이유 {case_id} {item}",
    }


def judged_run(tmp_path: Path) -> Path:
    write_jsonl(tmp_path / "runs.jsonl", many_rows())
    passing = [
        judgment(f"a-q1-{number}", item, verdict)
        for number in range(1, 21)
        for item, verdict in (("grounded", "yes"), ("motive", "no"))
    ]
    passing[1] = judgment("a-q1-1", "motive", "yes")
    write_jsonl(tmp_path / "judgments.jsonl", passing)
    return tmp_path


def export(module: ModuleType, run: Path, out: Path, seed: int) -> list[dict[str, Any]]:
    argv = ["export-sample", "--run", str(run), "--seed", str(seed), "--out", str(out)]
    assert module.main(argv) == 0
    return read_jsonl(out)


def test_export_holds_every_flagged_case_and_a_fifth_of_the_rest(
    agent_eval_score: ModuleType, tmp_path: Path
) -> None:
    run = judged_run(tmp_path)

    exported = export(agent_eval_score, run, tmp_path / "sample.jsonl", seed=7)

    case_ids = [row["case_id"] for row in exported]
    assert "a-q1-1" in case_ids
    assert len(case_ids) == 1 + 4
    assert case_ids == sorted(case_ids)


def test_export_has_no_judge_verdict_or_reason(
    agent_eval_score: ModuleType, tmp_path: Path
) -> None:
    run = judged_run(tmp_path)

    exported = export(agent_eval_score, run, tmp_path / "sample.jsonl", seed=7)

    text = (tmp_path / "sample.jsonl").read_text(encoding="utf-8")
    assert "판정 이유" not in text
    for row in exported:
        assert set(row) == {
            "candidate",
            "case_id",
            "turn",
            "persona",
            "bundle",
            "correct_kind",
            "items",
            "previous_turns",
            "question",
            "answer",
            "evidence",
        }


def test_the_same_seed_exports_the_same_sample(
    agent_eval_score: ModuleType, tmp_path: Path
) -> None:
    run = judged_run(tmp_path)
    samples = {
        seed: [
            row["case_id"]
            for row in export(agent_eval_score, run, tmp_path / f"{seed}.jsonl", seed)
        ]
        for seed in range(6)
    }

    again = [
        row["case_id"]
        for row in export(agent_eval_score, run, tmp_path / "again.jsonl", seed=3)
    ]
    assert again == samples[3]
    assert len({tuple(sample) for sample in samples.values()}) > 1


def test_a_candidate_of_the_judging_model_exports_every_answer(
    agent_eval_score: ModuleType, tmp_path: Path
) -> None:
    candidate = f"{JUDGE_MODEL}@medium"
    write_jsonl(tmp_path / "runs.jsonl", many_rows(candidate))
    write_jsonl(
        tmp_path / "judgments.jsonl",
        [
            judgment(f"a-q1-{number}", item, verdict) | {"candidate": candidate}
            for number in range(1, 21)
            for item, verdict in (("grounded", "yes"), ("motive", "no"))
        ],
    )

    exported = export(agent_eval_score, tmp_path, tmp_path / "sample.jsonl", seed=7)

    assert len(exported) == 20


# -- import --------------------------------------------------------------------


def independent(case_id: str, item: str, verdict: str = "no") -> dict[str, Any]:
    return {
        "candidate": CANDIDATE,
        "case_id": case_id,
        "turn": 1,
        "item": item,
        "verdict": verdict,
        "reason": "독립 세션의 이유",
    }


def import_file(
    module: ModuleType,
    run: Path,
    rows: list[dict[str, Any]],
    grader: str = "independent",
) -> int:
    path = write_jsonl(run / f"{grader}.jsonl", rows)
    return module.main(
        [
            "import",
            "--run",
            str(run),
            "--judgments",
            str(path),
            "--grader",
            grader,
            "--grader-model",
            "anthropic:claude-fable-5-2",
        ]
    )


def test_import_appends_rows_of_the_grader(
    agent_eval_score: ModuleType, run: Path
) -> None:
    rows = [independent("a-q1-1", "grounded", "yes"), independent("a-q1-1", "motive")]

    assert import_file(agent_eval_score, run, rows) == 0
    assert import_file(agent_eval_score, run, rows[:1], grader="final") == 0

    assert [
        (row["grader"], row["grader_model"], row["item"], row["verdict"], row["reason"])
        for row in judgments(run)
    ] == [
        (
            "independent",
            "anthropic:claude-fable-5-2",
            "grounded",
            "yes",
            "독립 세션의 이유",
        ),
        (
            "independent",
            "anthropic:claude-fable-5-2",
            "motive",
            "no",
            "독립 세션의 이유",
        ),
        ("final", "anthropic:claude-fable-5-2", "grounded", "yes", "독립 세션의 이유"),
    ]


@pytest.mark.parametrize(
    "bad",
    [
        independent("a-q1-1", "grounded", "maybe"),
        independent("a-q1-1", "guidance_given"),
        independent("a-q9-9", "grounded"),
        independent("a-q1-1", "grounded") | {"reason": " "},
        independent("a-q1-1", "grounded") | {"extra": 1},
        {"candidate": CANDIDATE, "case_id": "a-q1-1", "turn": 1, "item": "grounded"},
        independent("a-q1-1", "motive"),
    ],
)
def test_a_broken_import_appends_nothing(
    agent_eval_score: ModuleType, run: Path, bad: dict[str, Any]
) -> None:
    rows = [independent("a-q1-1", "motive"), bad]

    assert import_file(agent_eval_score, run, rows) == 2

    assert judgments(run) == []


def test_import_rejects_an_item_the_grader_already_judged(
    agent_eval_score: ModuleType, run: Path
) -> None:
    rows = [independent("a-q1-1", "motive")]
    assert import_file(agent_eval_score, run, rows) == 0

    assert import_file(agent_eval_score, run, rows) == 2
    assert len(judgments(run)) == 1


def test_import_rejects_a_grader_model_without_provider(
    agent_eval_score: ModuleType, run: Path
) -> None:
    path = write_jsonl(run / "in.jsonl", [independent("a-q1-1", "motive")])

    code = agent_eval_score.main(
        [
            "import",
            "--run",
            str(run),
            "--judgments",
            str(path),
            "--grader",
            "final",
            "--grader-model",
            "fable",
        ]
    )

    assert code == 2
    assert judgments(run) == []

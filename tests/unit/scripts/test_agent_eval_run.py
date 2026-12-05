"""``agent_eval_run.py run`` without a database: the refusals before any DB
connection or model call (AC-9305), the clock, the limit waits, the resume
plan and the wrapped answer model (AC-9218 status reading)."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
)

from mosemo.agent.domain.answers import (
    ActivityQueryRunners,
    AnswerModelError,
    AnswerModelFailure,
    AnswerRequest,
)
from mosemo.agent.domain.evidence import EvidencePeriod, UsageEvidence
from mosemo.agent.infrastructure.answer_model import PROMPT_VERSION
from tests.support.agent_eval import (
    CANDIDATE_MODEL,
    USAGE_CALL,
    EvalCall,
    EvalModel,
    EvalRun,
    answers,
    case,
    follow_up,
    http_error,
    text,
    tool_calls,
    write_questions,
)

HOST = "eval-db.invalid"
SEOUL = ZoneInfo("Asia/Seoul")
NOON = datetime(2026, 11, 27, 12, tzinfo=SEOUL)


@pytest.fixture
def no_database(agent_eval_run: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """DB_* pointing at a host that does not exist; connecting fails the test."""
    for name, value in (
        ("DB_DATABASE", "eval"),
        ("DB_USER", "eval"),
        ("DB_PASSWORD", "eval-password"),
        ("DB_HOST", HOST),
        ("DB_PORT", "5432"),
    ):
        monkeypatch.setenv(name, value)

    def no_engine(*args: object, **kwargs: object) -> None:
        raise AssertionError("the run connected to the database")

    monkeypatch.setattr(agent_eval_run, "create_async_engine", no_engine)


@pytest.fixture
def eval_run(agent_eval_run: ModuleType, tmp_path: Path, no_database: None) -> EvalRun:
    return EvalRun(
        module=agent_eval_run,
        host=HOST,
        questions=write_questions(
            tmp_path / "questions.toml",
            [
                case("a-q5-1", "이번 주 크롬 사용 시간은?"),
                follow_up("a-follow_up-1", "지난주 이탈은?", "그 전 주는?"),
            ],
        ),
        out=tmp_path / "out",
        model=EvalModel(answers),
    )


def _row(**values: Any) -> dict[str, Any]:
    return {
        "candidate": CANDIDATE_MODEL,
        "case_id": "a-q5-1",
        "turn": 1,
        "outcome": "answered",
        "attempt": 1,
        "prompt_version": PROMPT_VERSION,
        "question_id": "0193a1b2-0000-7000-8000-000000000001",
        "conversation_id": "0193a1b2-0000-7000-8000-000000000002",
        "clock_at": NOON.isoformat(),
        **values,
    }


# -- refusals before any connection (AC-9305) --------------------------------------


def test_a_host_other_than_db_host_is_refused(
    eval_run: EvalRun, capsys: pytest.CaptureFixture[str]
) -> None:
    eval_run.host = "prod-db.example.com"

    assert eval_run() == 2
    assert "does not match DB_HOST" in capsys.readouterr().err
    assert eval_run.model.calls == []
    assert not eval_run.out.exists()


def test_a_budget_short_of_the_remaining_questions_is_refused(
    eval_run: EvalRun, capsys: pytest.CaptureFixture[str]
) -> None:
    """Three questions may make 3 x 8 = 24 model requests."""
    assert eval_run(max_requests=23) == 2
    assert "24 model requests" in capsys.readouterr().err
    assert eval_run.model.calls == []


def test_an_out_directory_inside_a_git_work_tree_is_refused(
    eval_run: EvalRun, capsys: pytest.CaptureFixture[str]
) -> None:
    eval_run.out = Path(__file__).resolve().parent / "agent-eval-out"

    assert eval_run() == 2
    assert "git work tree" in capsys.readouterr().err
    assert not eval_run.out.exists()


def test_an_out_directory_with_another_prompt_version_is_refused(
    eval_run: EvalRun, capsys: pytest.CaptureFixture[str]
) -> None:
    eval_run.write_rows([_row(prompt_version="agent-answer-v1")])

    assert eval_run() == 2
    assert "agent-answer-v1" in capsys.readouterr().err
    assert eval_run.model.calls == []


def test_another_candidate_prompt_version_does_not_refuse(
    eval_run: EvalRun, agent_eval_run: ModuleType
) -> None:
    """Only the same candidate's rows count; this run then needs the DB."""
    eval_run.write_rows(
        [_row(candidate=f"{CANDIDATE_MODEL}@low", prompt_version="agent-answer-v1")]
    )

    with pytest.raises(AssertionError, match="connected to the database"):
        eval_run()


def test_the_model_needs_a_provider_prefix(eval_run: EvalRun) -> None:
    assert eval_run("--model", "claude-haiku-5-5") == 2


def test_the_effort_is_low_medium_or_high(eval_run: EvalRun) -> None:
    assert eval_run("--effort", "max") == 2


def test_max_requests_is_required(agent_eval_run: ModuleType) -> None:
    with pytest.raises(SystemExit) as exited:
        agent_eval_run.main(
            [
                "run",
                "--model",
                CANDIDATE_MODEL,
                "--out",
                "/tmp/x",
                "--confirm-host",
                "h",
            ]
        )
    assert exited.value.code == 2


# -- candidate, clock and waits ------------------------------------------------------


def test_the_candidate_carries_the_effort(agent_eval_run: ModuleType) -> None:
    assert agent_eval_run.candidate_name("anthropic:m", None) == "anthropic:m"
    assert agent_eval_run.candidate_name("anthropic:m", "low") == "anthropic:m@low"


def test_the_clock_moves_one_second_at_every_read(agent_eval_run: ModuleType) -> None:
    clock = agent_eval_run.SteppingClock(NOON)

    assert clock.peek() == NOON
    assert [clock(), clock()] == [NOON, NOON + timedelta(seconds=1)]
    assert clock.last == NOON + timedelta(seconds=1)
    assert clock.peek() == NOON + timedelta(seconds=2)


def test_the_clock_starts_at_noon_or_after_the_latest_row(
    agent_eval_run: ModuleType,
) -> None:
    start_time = agent_eval_run.start_time
    before_noon = (NOON - timedelta(hours=1)).astimezone(UTC).isoformat()
    after_noon = (NOON + timedelta(minutes=5)).astimezone(UTC).isoformat()

    assert start_time([], noon=NOON) == NOON
    assert start_time([{"clock_at": before_noon}], noon=NOON) == NOON
    assert start_time(
        [{"clock_at": after_noon}, {"clock_at": before_noon}], noon=NOON
    ) == NOON + timedelta(minutes=5, seconds=1)


def test_the_reference_date_of_the_committed_accounts(
    agent_eval_run: ModuleType,
) -> None:
    accounts = agent_eval_run.load_accounts(agent_eval_run.ACCOUNTS_PATH)

    assert accounts.reference_date == date(2026, 11, 27)
    assert accounts.noon == NOON
    assert accounts.midnight == datetime(2026, 11, 28, tzinfo=SEOUL)
    assert accounts.subject("b") == "agent-eval-1-b"


@pytest.mark.parametrize(
    ("retries", "retry_after", "wait"),
    [(0, None, 30), (1, None, 60), (2, None, 120), (3, None, 240), (4, None, 300)],
)
def test_a_limit_error_without_retry_after_waits_from_30_seconds_doubling(
    agent_eval_run: ModuleType, retries: int, retry_after: float | None, wait: float
) -> None:
    assert agent_eval_run.limit_wait(retries, retry_after) == wait


def test_retry_after_is_waited_as_given(agent_eval_run: ModuleType) -> None:
    assert agent_eval_run.limit_wait(5, 7.0) == 7.0


# -- resume plan ---------------------------------------------------------------------


def test_remaining_counts_from_the_first_unanswered_question(
    agent_eval_run: ModuleType,
) -> None:
    cases = agent_eval_run.parse_cases(
        {
            "cases": [
                case("a-q5-1", "q"),
                follow_up("a-follow_up-1", "t1", "t2", "t3"),
                case("a-q6-1", "q"),
            ]
        }
    )
    progress = agent_eval_run.Progress(
        [
            _row(case_id="a-q5-1"),
            _row(case_id="a-follow_up-1"),
            _row(case_id="a-follow_up-1", turn=2, outcome="model_error", attempt=1),
            _row(case_id="a-q6-1", outcome="model_error", attempt=4),
        ]
    )

    assert progress.remaining(cases) == 2
    assert progress.last_failure("a-follow_up-1", 2)["attempt"] == 1


# -- the wrapped answer model ---------------------------------------------------------


class _Failing:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def answer(self, request: object, **runners: object) -> object:
        raise self.error


def _runners() -> dict[str, Any]:
    async def run(arguments: Any) -> Any:
        return arguments

    return {
        "queries": ActivityQueryRunners(
            lapse_pattern=run,
            lapse_context=run,
            usage=run,
            target_transitions=run,
        ),
        "on_text": lambda note: None,
        "stop": asyncio.Event(),
    }


@pytest.mark.asyncio
async def test_the_wrapped_model_reads_the_http_status_and_raises_the_same_error(
    agent_eval_run: ModuleType,
) -> None:
    error = AnswerModelError(AnswerModelFailure.MODEL_ERROR)
    error.__cause__ = http_error(429, retry_after=12)
    observed = agent_eval_run.ObservedAnswerModel(_Failing(error))

    with pytest.raises(AnswerModelError) as raised:
        await observed.answer(object(), **_runners())

    assert raised.value is error
    assert (observed.http_status, observed.retry_after) == (429, 12)
    assert observed.draft is None
    observed.start()
    assert (observed.http_status, observed.retry_after) == (None, None)


@pytest.mark.asyncio
async def test_the_wrapped_model_leaves_other_errors_alone(
    agent_eval_run: ModuleType,
) -> None:
    error = AnswerModelError(AnswerModelFailure.REQUEST_LIMIT)
    observed = agent_eval_run.ObservedAnswerModel(_Failing(error))

    with pytest.raises(AnswerModelError):
        await observed.answer(object(), **_runners())

    assert observed.http_status is None


@pytest.mark.parametrize("row", [[1], {"candidate": CANDIDATE_MODEL}])
def test_rows_must_be_objects_with_the_resume_fields(
    agent_eval_run: ModuleType, tmp_path: Path, row: object
) -> None:
    path = tmp_path / "runs.jsonl"
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")

    with pytest.raises(agent_eval_run.RunRefusedError):
        agent_eval_run.read_rows(path)


def test_a_malformed_row_in_out_is_refused(eval_run: EvalRun) -> None:
    eval_run.write_rows([{"candidate": CANDIDATE_MODEL}])

    assert eval_run() == 2


def _parts(messages: list[Any], kind: type, part: type) -> list[Any]:
    return [
        item
        for message in messages
        if isinstance(message, kind)
        for item in message.parts
        if isinstance(item, part)
    ]


@pytest.mark.asyncio
async def test_a_cancelled_answer_keeps_the_query_call_and_result(
    agent_eval_run: ModuleType,
) -> None:
    """The second response never comes; the caller's timeout cancels it."""

    async def reply(call: EvalCall) -> ModelResponse:
        if not call.answered_tools():
            return tool_calls(USAGE_CALL)
        await asyncio.sleep(60)
        return text()

    async def usage(arguments: object) -> UsageEvidence:
        day = NOON.date()
        return UsageEvidence(period=EvidencePeriod(first=day, last=day))

    observed = agent_eval_run.ObservedAnswerModel(EvalModel(reply).answer_model())
    runners = _runners()
    runners["queries"] = replace(runners["queries"], usage=usage)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):
            await observed.answer(
                AnswerRequest(
                    prior_turns=(),
                    today=NOON.date(),
                    timezone="Asia/Seoul",
                    labels=(),
                    question="이번 주 사용 시간은?",
                ),
                **runners,
            )

    [call] = _parts(observed.messages, ModelResponse, ToolCallPart)
    [result] = _parts(observed.messages, ModelRequest, ToolReturnPart)
    assert call.tool_name == result.tool_name == "usage"
    assert result.tool_call_id == call.tool_call_id
    observed.start()
    assert observed.messages == []

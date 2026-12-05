"""Stand-ins of the agent evaluation run (`scripts/agent_eval_run.py run`): a
PydanticAI function model that records its input and answers as a test
scripts it, question set files, and the CLI run with injected waits."""

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, cast

from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.usage import RequestUsage

from mosemo.agent.bootstrap import PydanticAIAnswerModel
from tests.support.agent import StreamedFunctionModel

MODEL_NAME = "eval-stand-in"
CANDIDATE_MODEL = "anthropic:claude-haiku-5-5"
ANSWER_TEXT = "최근 30일 동안 이탈은 오후에 많았습니다."
USAGE = RequestUsage(input_tokens=120, output_tokens=30, cache_read_tokens=80)
TOOL_CALL_USAGE = RequestUsage(input_tokens=100, output_tokens=10)


@dataclass(frozen=True, kw_only=True)
class EvalCall:
    """One model request: its messages, agent info and the question it is for."""

    messages: list[ModelMessage]
    info: AgentInfo

    @property
    def question(self) -> str:
        """The new question: the last part of the run's own user prompt."""
        for message in reversed(self.messages):
            if not isinstance(message, ModelRequest):
                continue
            for part in message.parts:
                if isinstance(part, UserPromptPart) and isinstance(part.content, list):
                    return cast(str, part.content[-1])
        raise AssertionError("no user prompt")

    @property
    def current_values(self) -> dict[str, Any]:
        for message in reversed(self.messages):
            if not isinstance(message, ModelRequest):
                continue
            for part in message.parts:
                if isinstance(part, UserPromptPart) and isinstance(part.content, list):
                    values = cast(str, part.content[0])
                    return json.loads(values.partition("\n")[2])
        raise AssertionError("no user prompt")

    def answered_tools(self) -> bool:
        """Whether the last request returns tool results or retry prompts."""
        last = self.messages[-1]
        return isinstance(last, ModelRequest) and any(
            isinstance(part, (ToolReturnPart, RetryPromptPart)) for part in last.parts
        )


type Reply = Callable[[EvalCall], ModelResponse | Awaitable[ModelResponse]]


class EvalModel:
    """A function model that answers with `reply` and keeps every request."""

    def __init__(self, reply: Reply) -> None:
        self.reply = reply
        self.calls: list[EvalCall] = []

    async def __call__(
        self, messages: list[ModelMessage], info: AgentInfo
    ) -> ModelResponse:
        call = EvalCall(messages=list(messages), info=info)
        self.calls.append(call)
        response = self.reply(call)
        if isinstance(response, ModelResponse):
            return response
        return await response

    def answer_model(self) -> PydanticAIAnswerModel:
        return PydanticAIAnswerModel(StreamedFunctionModel(self, model_name=MODEL_NAME))

    def questions(self) -> list[str]:
        """The question of every first request of an answer, in order."""
        return [call.question for call in self.calls if not call.answered_tools()]


def text(content: str = ANSWER_TEXT) -> ModelResponse:
    return ModelResponse(parts=[TextPart(content=content)], usage=USAGE)


def tool_calls(*calls: tuple[str, dict[str, Any]]) -> ModelResponse:
    return ModelResponse(
        parts=[ToolCallPart(name, args) for name, args in calls],
        usage=TOOL_CALL_USAGE,
    )


def http_error(
    status: int, *, retry_after: float | None = None, body: object = None
) -> ModelHTTPError:
    headers = None if retry_after is None else {"Retry-After": f"{retry_after:g}"}
    return ModelHTTPError(status, MODEL_NAME, body, headers=headers)


def raises(error: Exception) -> Reply:
    def reply(call: EvalCall) -> ModelResponse:
        raise error

    return reply


def answers(call: EvalCall) -> ModelResponse:
    return text()


USAGE_CALL = ("usage", {"period": {"kind": "this_week"}})


def queries_once(call: EvalCall) -> ModelResponse:
    """One usage query, then the answer."""
    return text() if call.answered_tools() else tool_calls(USAGE_CALL)


# -- question set files ----------------------------------------------------------


def case(
    case_id: str,
    *turns: str,
    bundle: str = "types",
    expected: str = "facts",
    has_period: bool = True,
) -> dict[str, Any]:
    """A question set case; the persona is the id's first part."""
    return {
        "id": case_id,
        "persona": case_id.partition("-")[0],
        "bundle": bundle,
        "expected": expected,
        "has_period": has_period,
        "turns": list(turns),
    }


def follow_up(case_id: str, *turns: str) -> dict[str, Any]:
    return case(
        case_id, *turns, bundle="follow_up", expected="conclusion", has_period=False
    )


def write_questions(path: Path, cases: Sequence[dict[str, Any]]) -> Path:
    """`cases` as a questions TOML file (JSON strings are TOML basic strings)."""
    lines = []
    for item in cases:
        lines.append("[[cases]]")
        for key, value in item.items():
            lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# -- the CLI ---------------------------------------------------------------------


@dataclass(kw_only=True)
class EvalRun:
    """`agent_eval_run.py run` with the stand-in model, recording the waits."""

    module: ModuleType
    host: str
    questions: Path
    out: Path
    model: EvalModel
    accounts: Path | None = None
    sleeps: list[float] = field(default_factory=list)
    _ticks: int = 0

    def __call__(self, *args: str, max_requests: int = 1000) -> int:
        async def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)

        def monotonic() -> float:
            self._ticks += 1
            return self._ticks * 0.25

        argv = [
            "run",
            "--model",
            CANDIDATE_MODEL,
            "--out",
            str(self.out),
            "--confirm-host",
            self.host,
            "--max-requests",
            str(max_requests),
            "--questions",
            str(self.questions),
            *(["--accounts", str(self.accounts)] if self.accounts else []),
            *args,
        ]
        try:
            return self.module.main(
                argv,
                answer_model=self.model.answer_model(),
                sleep=sleep,
                monotonic=monotonic,
            )
        except SystemExit as exc:
            return cast(int, exc.code)

    @property
    def runs_file(self) -> Path:
        return self.out / "runs.jsonl"

    def rows(self) -> list[dict[str, Any]]:
        if not self.runs_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.runs_file.read_text(encoding="utf-8").splitlines()
            if line
        ]

    @property
    def transcripts_file(self) -> Path:
        return self.out / "transcripts.jsonl"

    def transcripts(self) -> list[dict[str, Any]]:
        if not self.transcripts_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.transcripts_file.read_text(encoding="utf-8").splitlines()
            if line
        ]

    def write_rows(self, rows: Sequence[dict[str, Any]]) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        with self.runs_file.open("a", encoding="utf-8") as output:
            for row in rows:
                output.write(json.dumps(row, ensure_ascii=False) + "\n")

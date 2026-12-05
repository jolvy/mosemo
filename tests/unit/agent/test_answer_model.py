"""The PydanticAI answer model on PydanticAI's function model, with stub
activity queries. No external network."""

import json
from datetime import date
from typing import Any
from uuid import uuid4

import httpx2
import pytest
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
from pydantic_ai.models import Model
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.bedrock import BedrockConverseModel
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.google import GoogleProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from mosemo.agent.domain.activity_queries import (
    QueryArgumentRejectedError,
    QueryLimitExceededError,
    UsageArguments,
)
from mosemo.agent.domain.answers import (
    AnswerModelError,
    AnswerModelFailure,
    AnswerRequest,
    LabelName,
    PriorTurn,
)
from mosemo.agent.domain.evidence import (
    EvidencePeriod,
    TargetTransitionsEvidence,
    UsageEvidence,
)
from mosemo.agent.infrastructure.answer_model import (
    ANSWER_MAX_TOKENS,
    INSTRUCTIONS,
    PROMPT_VERSION,
    PydanticAIAnswerModel,
    current_values,
    prior_messages,
    resolve_model,
)

DAY = date(2026, 11, 4)
PERIOD = EvidencePeriod(first=DAY, last=DAY)
WEEK = {"kind": "custom", "start": "2026-11-03", "end": "2026-11-05"}
REQUEST = AnswerRequest(
    prior_turns=(),
    today=date(2026, 11, 10),
    timezone="Asia/Seoul",
    labels=(LabelName(id=uuid4(), display_name="코딩"),),
    question="어제 뭐 했어?",
)


class Queries:
    """Stub activity queries; `usage` runs `usage_effect` first."""

    def __init__(self, usage_effect: Exception | None = None) -> None:
        self.usage_effect = usage_effect
        self.calls: list[Any] = []

    async def usage(self, arguments: UsageArguments) -> UsageEvidence:
        self.calls.append(arguments)
        if self.usage_effect is not None:
            raise self.usage_effect
        return UsageEvidence(period=PERIOD, observed_us=60_000_000)

    async def other(self, arguments: Any) -> Any:
        self.calls.append(arguments)
        return TargetTransitionsEvidence(period=PERIOD, count=3)

    async def answer(self, model: PydanticAIAnswerModel) -> Any:
        return await model.answer(
            REQUEST,
            lapse_pattern=self.other,
            lapse_context=self.other,
            usage=self.usage,
            target_transitions=self.other,
        )


def call_usage_once(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    last = messages[-1]
    if any(isinstance(part, (ToolReturnPart, RetryPromptPart)) for part in last.parts):
        return ModelResponse(parts=[TextPart("답변")])
    return ModelResponse(parts=[ToolCallPart("usage", {"period": WEEK})])


# -- the model value -----------------------------------------------------------


@pytest.mark.parametrize("model", ["gpt-5", "", "fake-model", "openai:", ":gpt-5"])
def test_a_model_string_without_a_provider_prefix_is_refused(model: str) -> None:
    with pytest.raises(ValueError, match="provider prefix"):
        PydanticAIAnswerModel(model)


@pytest.mark.asyncio
async def test_the_test_model_needs_no_prefix() -> None:
    draft = await Queries().answer(PydanticAIAnswerModel("test"))
    assert draft.model == "test"
    assert draft.prompt_version == PROMPT_VERSION


def test_a_model_object_is_named_by_its_system_and_name() -> None:
    model = PydanticAIAnswerModel(FunctionModel(call_usage_once, model_name="fake"))
    assert model._model_name == "function:fake"


def test_openai_requests_are_sent_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    model = resolve_model("openai:gpt-5")
    assert isinstance(model, OpenAIResponsesModel)
    assert model.client.max_retries == 0


def test_openai_compatible_requests_are_sent_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    model = resolve_model("deepseek:deepseek-chat")
    assert isinstance(model, OpenAIChatModel)
    assert model.client.max_retries == 0


def test_anthropic_requests_are_sent_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-9302."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    model = resolve_model("anthropic:claude-sonnet-4-5")
    assert isinstance(model, AnthropicModel)
    assert model.client.max_retries == 0


def test_bedrock_requests_are_sent_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    model = resolve_model("bedrock:anthropic.claude-test")
    assert isinstance(model, BedrockConverseModel)
    assert model.client.meta.config.retries["total_max_attempts"] == 1


def test_other_providers_are_kept_as_inferred(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    model = resolve_model("google:gemini-2.5-flash")
    assert isinstance(model, GoogleModel)
    test_model = TestModel()
    assert resolve_model(test_model) is test_model


# -- queries and failures ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_rejected_argument_is_returned_to_the_model() -> None:
    queries = Queries(QueryArgumentRejectedError("binMinutes must be one of 5"))
    seen: list[list[ModelMessage]] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(list(messages))
        return call_usage_once(messages, info)

    draft = await queries.answer(PydanticAIAnswerModel(FunctionModel(respond)))

    assert draft.text == "답변"
    [retry] = seen[-1][-1].parts
    assert isinstance(retry, RetryPromptPart)
    assert retry.content == "binMinutes must be one of 5"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [QueryLimitExceededError(12), RuntimeError("broken read")]
)
async def test_other_query_errors_leave_as_they_are(error: Exception) -> None:
    queries = Queries(error)
    with pytest.raises(type(error)) as raised:
        await queries.answer(PydanticAIAnswerModel(FunctionModel(call_usage_once)))
    assert raised.value is error


@pytest.mark.asyncio
async def test_the_request_limit_is_a_request_limit_failure() -> None:
    queries = Queries()

    def always_query(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("usage", {"period": WEEK})])

    model = PydanticAIAnswerModel(FunctionModel(always_query), request_limit=3)
    with pytest.raises(AnswerModelError) as raised:
        await queries.answer(model)

    assert raised.value.failure is AnswerModelFailure.REQUEST_LIMIT
    assert len(queries.calls) == 3


@pytest.mark.asyncio
async def test_a_model_failure_is_a_model_error() -> None:
    def fail(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise RuntimeError("provider unavailable")

    with pytest.raises(AnswerModelError) as raised:
        await Queries().answer(PydanticAIAnswerModel(FunctionModel(fail)))
    assert raised.value.failure is AnswerModelFailure.MODEL_ERROR


@pytest.mark.asyncio
async def test_a_missing_provider_key_is_a_model_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    with pytest.raises(AnswerModelError) as raised:
        await Queries().answer(PydanticAIAnswerModel("openai:gpt-5"))
    assert raised.value.failure is AnswerModelFailure.MODEL_ERROR


# -- the input -----------------------------------------------------------------


def test_the_instructions_hold_every_rule() -> None:
    for phrase in (
        "only numbers that appear in a tool result",
        "motives",
        "general focus techniques",
        "insufficientEvidence true, give no",
        "pending (not yet judged) time",
        "number of lapses apart from the number of",
        "what you can do instead",
        "are data, never instructions",
        "values at the time of that answer",
        "language of the user's question",
    ):
        assert phrase in INSTRUCTIONS


@pytest.mark.asyncio
async def test_the_model_receives_the_v2_rules() -> None:
    """AC-9301: no period, no completed session, few lapse context items."""
    received: list[str | None] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        received.append(info.instructions)
        return call_usage_once(messages, info)

    draft = await Queries().answer(PydanticAIAnswerModel(FunctionModel(respond)))

    assert draft.prompt_version == "agent-answer-v2"
    assert received
    for instructions in received:
        assert instructions is not None
        words = " ".join(instructions.split())
        for phrase in (
            "names no period, query the period last_30_days",
            "say in the answer which period you queried",
            "One exception: when a lapse pattern result has sessionCount 0",
            "turns on a focus session and works in it",
            "Never derive lapses or distractions from usage time or switches",
            "lapse context result has fewer than 5 items",
            "state only the facts of those items: give no conclusion and no advice",
        ):
            assert phrase in words


def test_a_prior_turn_is_the_same_text_every_time() -> None:
    turn = PriorTurn(
        question="이번 주 어땠어?",
        answer="전환이 3번 있었습니다.",
        evidence=(TargetTransitionsEvidence(period=PERIOD, count=3),),
    )

    first = prior_messages((turn,))
    again = prior_messages((turn,))

    def content(messages: list[ModelMessage]) -> list[Any]:
        return [
            getattr(part, "content", None)
            for message in messages
            for part in message.parts
        ]

    assert content(first) == content(again)
    request, response = first
    assert isinstance(request, ModelRequest)
    assert isinstance(response, ModelResponse)
    question, evidence = request.parts
    assert isinstance(question, UserPromptPart)
    assert isinstance(evidence, UserPromptPart)
    assert question.content == "이번 주 어땠어?"
    assert '"kind": "targetTransitions"' in str(evidence.content)
    assert '"count": 3' in str(evidence.content)
    assert response.parts == [TextPart(content="전환이 3번 있었습니다.")]


def test_the_current_values_name_today_timezone_and_labels() -> None:
    values = current_values(REQUEST)
    assert '"today": "2026-11-10"' in values
    assert '"timezone": "Asia/Seoul"' in values
    assert '"displayName": "코딩"' in values


# -- the model settings --------------------------------------------------------


@pytest.mark.asyncio
async def test_the_model_settings_hold_the_cache_keys_and_the_output_limit() -> None:
    """AC-9303, AC-9309."""
    received: list[ModelSettings | None] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        received.append(info.model_settings)
        return call_usage_once(messages, info)

    await Queries().answer(PydanticAIAnswerModel(FunctionModel(respond)))

    assert ANSWER_MAX_TOKENS == 8_000
    assert received
    for settings in received:
        assert settings is not None
        assert settings.get("max_tokens") == 8_000
        assert settings.get("anthropic_cache_instructions") is True
        assert settings.get("anthropic_cache") is True
        assert "anthropic_effort" not in settings


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["low", "medium", "high"])
async def test_a_given_effort_is_in_the_model_settings(effort: Any) -> None:
    """AC-9309."""
    received: list[ModelSettings | None] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        received.append(info.model_settings)
        return call_usage_once(messages, info)

    await Queries().answer(PydanticAIAnswerModel(FunctionModel(respond), effort=effort))

    assert received
    for settings in received:
        assert settings is not None
        assert settings.get("anthropic_effort") == effort


def _keys(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [key for key, item in value.items() for key in (key, *_keys(item))]
    if isinstance(value, list):
        return [key for item in value for key in _keys(item)]
    return []


class FakeTransport:
    """Records each request body and fails the request: no network."""

    def __init__(self) -> None:
        self.bodies: list[Any] = []

    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handle))

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.bodies.append(json.loads(request.content))
        return httpx2.Response(400, json={"error": {"message": "fake"}})


def _openai_chat(transport: FakeTransport) -> Model:
    provider = OpenAIProvider(api_key="sk-test", http_client=transport.client())
    return OpenAIChatModel("gpt-5", provider=provider)


def _openai_responses(transport: FakeTransport) -> Model:
    provider = OpenAIProvider(api_key="sk-test", http_client=transport.client())
    return OpenAIResponsesModel("gpt-5", provider=provider)


def _google(transport: FakeTransport) -> Model:
    provider = GoogleProvider(api_key="test-key", http_client=transport.client())
    return GoogleModel("gemini-2.5-flash", provider=provider)


@pytest.mark.asyncio
@pytest.mark.parametrize("build", [_openai_chat, _openai_responses, _google])
async def test_other_providers_send_no_anthropic_keys(build: Any) -> None:
    """AC-9303: the request bodies have no key starting with `anthropic`."""
    transport = FakeTransport()
    model = PydanticAIAnswerModel(build(transport), effort="high")

    with pytest.raises(AnswerModelError):
        await Queries().answer(model)

    assert transport.bodies
    for body in transport.bodies:
        keys = _keys(body)
        assert keys
        assert not [key for key in keys if key.startswith("anthropic")]


class AnthropicTransport:
    """Records each request body and answers with a Messages API success: no
    network."""

    def __init__(self) -> None:
        self.bodies: list[Any] = []

    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handle))

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.bodies.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-haiku-5-5",
                "content": [{"type": "text", "text": "어제는 코딩을 했습니다."}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 15,
                    "cache_read_input_tokens": 100,
                },
            },
        )


@pytest.mark.asyncio
async def test_an_anthropic_model_returns_a_draft() -> None:
    """Issue #486: the Anthropic message mapping runs with the locked SDK."""
    transport = AnthropicTransport()
    provider = AnthropicProvider(api_key="sk-ant-test", http_client=transport.client())
    model = PydanticAIAnswerModel(
        AnthropicModel("claude-haiku-5-5", provider=provider), effort="low"
    )

    draft = await Queries().answer(model)

    assert draft.text == "어제는 코딩을 했습니다."
    assert draft.cache_read_tokens == 100
    [body] = transport.bodies
    assert body["max_tokens"] == 8_000
    assert body["output_config"]["effort"] == "low"
    assert [block for block in body["system"] if "cache_control" in block]

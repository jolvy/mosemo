"""The Gemini activity embedder over a mock transport (#481 AC-1)."""

import asyncio
import json
import logging

import httpx2
import pytest

from mosemo.labeling.domain.embeddings import ActivityEmbeddingError
from mosemo.labeling.infrastructure import embeddings
from mosemo.labeling.infrastructure.embeddings import GeminiActivityEmbedder

API_KEY = "gemini-test-key-6b1f"
BASE = "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001"


def vector(seed: int, size: int = 768) -> list[float]:
    return [seed + index / 1000 for index in range(size)]


def request_body(activity: str) -> dict[str, object]:
    return {
        "model": "models/gemini-embedding-001",
        "content": {"parts": [{"text": activity}]},
        "taskType": "SEMANTIC_SIMILARITY",
        "outputDimensionality": 768,
    }


class Recorder:
    """A mock transport handler that records requests and answers `reply`."""

    def __init__(self, reply: httpx2.Response) -> None:
        self.reply = reply
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.reply


def embedder(handler) -> GeminiActivityEmbedder:
    return GeminiActivityEmbedder(API_KEY, transport=httpx2.MockTransport(handler))


@pytest.mark.asyncio
async def test_one_activity_is_sent_as_one_embed_content_request() -> None:
    recorder = Recorder(httpx2.Response(200, json={"embedding": {"values": vector(1)}}))

    vectors = await embedder(recorder).embed(["Editor · main.py"])

    (request,) = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == f"{BASE}:embedContent"
    assert request.headers["x-goog-api-key"] == API_KEY
    assert json.loads(request.content) == request_body("Editor · main.py")
    assert vectors == [vector(1)]


@pytest.mark.asyncio
async def test_several_activities_are_sent_as_one_batch_in_input_order() -> None:
    recorder = Recorder(
        httpx2.Response(
            200,
            json={
                "embeddings": [
                    {"values": vector(1)},
                    {"values": vector(2)},
                    {"values": vector(3)},
                ]
            },
        )
    )

    vectors = await embedder(recorder).embed(["회의", "코드 작성", "메일"])

    (request,) = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == f"{BASE}:batchEmbedContents"
    assert request.headers["x-goog-api-key"] == API_KEY
    assert json.loads(request.content) == {
        "requests": [
            request_body("회의"),
            request_body("코드 작성"),
            request_body("메일"),
        ]
    }
    assert vectors == [vector(1), vector(2), vector(3)]


@pytest.mark.asyncio
async def test_no_activity_sends_nothing() -> None:
    recorder = Recorder(httpx2.Response(500))

    assert await embedder(recorder).embed([]) == []
    assert recorder.requests == []


def raising(error: Exception):
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise error

    return handler


FAILURES = {
    "single-dimension": (
        ["회의"],
        Recorder(httpx2.Response(200, json={"embedding": {"values": vector(1, 767)}})),
    ),
    "batch-dimension": (
        ["회의", "메일"],
        Recorder(
            httpx2.Response(
                200,
                json={
                    "embeddings": [{"values": vector(1)}, {"values": vector(2, 3072)}]
                },
            )
        ),
    ),
    "batch-count": (
        ["회의", "메일"],
        Recorder(httpx2.Response(200, json={"embeddings": [{"values": vector(1)}]})),
    ),
    "unreadable": (["회의"], Recorder(httpx2.Response(200, text="not json"))),
    "status-429": (["회의"], Recorder(httpx2.Response(429))),
    "status-500": (["회의", "메일"], Recorder(httpx2.Response(500))),
    "connect-error": (["회의"], raising(httpx2.ConnectError("refused"))),
    "transport-timeout": (["회의"], raising(httpx2.ReadTimeout("slow"))),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("activities", "handler"), FAILURES.values(), ids=FAILURES)
async def test_failures_raise_activity_embedding_error_without_the_key(
    activities: list[str], handler, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ActivityEmbeddingError) as raised:
        await embedder(handler).embed(activities)

    assert API_KEY not in str(raised.value)
    assert raised.value.__cause__ is None
    assert API_KEY not in caplog.text


@pytest.mark.asyncio
async def test_the_status_code_is_the_only_variable_part_of_the_message() -> None:
    with pytest.raises(ActivityEmbeddingError, match=r"^Gemini answered HTTP 503$"):
        await embedder(Recorder(httpx2.Response(503))).embed(["회의"])


@pytest.mark.asyncio
async def test_an_answer_slower_than_the_timeout_is_a_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(embeddings, "EMBEDDING_TIMEOUT_SECONDS", 0.01)
    caplog.set_level(logging.DEBUG)

    async def slow(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(1)
        return httpx2.Response(200, json={"embedding": {"values": vector(1)}})

    with pytest.raises(ActivityEmbeddingError) as raised:
        await embedder(slow).embed(["회의"])

    assert API_KEY not in str(raised.value)
    assert API_KEY not in caplog.text


def test_the_timeout_is_ten_seconds() -> None:
    assert embeddings.EMBEDDING_TIMEOUT_SECONDS == 10


@pytest.mark.parametrize(
    "key", ["", f" {API_KEY}", f"{API_KEY}\n", f"{API_KEY}키", f"{API_KEY}\x00"]
)
def test_a_malformed_key_is_rejected_without_its_value(key: str) -> None:
    with pytest.raises(ValueError, match="GOOGLE_API_KEY") as raised:
        GeminiActivityEmbedder(key)

    assert API_KEY not in str(raised.value)

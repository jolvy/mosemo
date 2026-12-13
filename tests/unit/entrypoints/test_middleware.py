import asyncio
import json

import pytest
from starlette.types import Message, Receive, Scope, Send

from mosemo.entrypoints.api.middleware import (
    BatchBodyLimitMiddleware,
    RedactSensitiveQueryStringMiddleware,
    RequestBodyLimitMiddleware,
)

BATCH_SCOPE = {
    "type": "http",
    "method": "POST",
    "path": "/api/v1/activities/batches",
    "headers": [],
}


def test_sensitive_callback_query_is_cleared_before_response_start() -> None:
    observed_query_strings: list[bytes] = []
    scope = {
        "type": "http",
        "path": "/api/v1/auth/kakao/callback",
        "query_string": b"code=secret&state=secret",
    }

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        query_string = scope["query_string"]
        assert isinstance(query_string, bytes)
        observed_query_strings.append(query_string)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            query_string = scope["query_string"]
            assert isinstance(query_string, bytes)
            observed_query_strings.append(query_string)

    asyncio.run(RedactSensitiveQueryStringMiddleware(app)(scope, receive, send))

    assert observed_query_strings == [
        b"code=secret&state=secret",
        b"",
    ]


def test_batch_body_limit_requires_positive_admission_timeout() -> None:
    async def app(scope, receive, send) -> None:
        raise AssertionError("must not be called")

    with pytest.raises(ValueError, match="admission timeout must be positive"):
        BatchBodyLimitMiddleware(app, admission_timeout=0)


@pytest.mark.asyncio
async def test_batch_body_limit_stops_when_client_disconnects_before_body() -> None:
    sent = []

    async def app(scope, receive, send) -> None:
        raise AssertionError("must not be called")

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message) -> None:
        sent.append(message)

    await BatchBodyLimitMiddleware(app)(dict(BATCH_SCOPE), receive, send)

    assert sent == []


@pytest.mark.asyncio
async def test_batch_body_limit_replays_body_once_then_reads_downstream() -> None:
    received = []

    async def app(scope, receive, send) -> None:
        received.append(await receive())
        received.append(await receive())

    messages = iter(
        [
            {"type": "http.request", "body": b"{", "more_body": True},
            {"type": "http.request", "body": b"}", "more_body": False},
            {"type": "http.disconnect"},
        ]
    )

    async def receive():
        return next(messages)

    async def send(message) -> None:
        raise AssertionError("must not respond")

    await BatchBodyLimitMiddleware(app)(dict(BATCH_SCOPE), receive, send)

    assert received == [
        {"type": "http.request", "body": b"{}", "more_body": False},
        {"type": "http.disconnect"},
    ]


@pytest.mark.asyncio
async def test_batch_admission_timeout_after_response_start_is_not_answered_twice() -> (
    None
):
    sent = []

    async def app(scope, receive, send) -> None:
        await receive()
        await send({"type": "http.response.start", "status": 202, "headers": []})
        await asyncio.Event().wait()

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message) -> None:
        sent.append(message)

    middleware = BatchBodyLimitMiddleware(app, admission_timeout=0.02)
    task = asyncio.create_task(middleware(dict(BATCH_SCOPE), receive, send))
    await asyncio.wait({task}, timeout=1)

    assert task.done(), "admission deadline did not cancel the application"
    assert isinstance(task.exception(), TimeoutError)

    assert sent == [{"type": "http.response.start", "status": 202, "headers": []}]


LIMIT = 256 * 1024
TOO_LARGE_BODY = {
    "error": {
        "status": "REQUEST_BODY_TOO_LARGE",
        "code": 413,
        "message": "Request body is too large",
        "details": [],
    }
}


def _http_scope(path: str, method: str = "PUT") -> Scope:
    return {"type": "http", "method": method, "path": path, "headers": []}


def _receive_from(messages: list[Message]) -> Receive:
    pending = iter(messages)

    async def receive() -> Message:
        return next(pending)

    return receive


async def _run_body_limit(
    scope: Scope, messages: list[Message]
) -> tuple[list[Message], list[Message]]:
    """Run the middleware; return what the next app received and what was sent."""
    received: list[Message] = []
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        received.append(await receive())

    async def send(message: Message) -> None:
        sent.append(message)

    await RequestBodyLimitMiddleware(app)(scope, _receive_from(messages), send)
    return received, sent


def _response(sent: list[Message]) -> tuple[int, dict[bytes, bytes], object]:
    start, body = sent
    assert start["type"] == "http.response.start"
    return start["status"], dict(start["headers"]), json.loads(body["body"])


COMPLETION = "/api/v1/focus-sessions/00000000-0000-0000-0000-000000000000/completion"


@pytest.mark.asyncio
async def test_body_limit_passes_a_body_of_exactly_the_limit() -> None:
    body = b"x" * LIMIT

    received, sent = await _run_body_limit(
        _http_scope(COMPLETION),
        [{"type": "http.request", "body": body, "more_body": False}],
    )

    assert received == [{"type": "http.request", "body": body, "more_body": False}]
    assert sent == []


@pytest.mark.asyncio
async def test_body_limit_rejects_one_byte_over_without_calling_the_app() -> None:
    received, sent = await _run_body_limit(
        _http_scope(COMPLETION),
        [{"type": "http.request", "body": b"x" * (LIMIT + 1), "more_body": False}],
    )

    assert received == []
    status, headers, body = _response(sent)
    assert status == 413
    assert body == TOO_LARGE_BODY
    assert b"cache-control" not in headers


@pytest.mark.asyncio
async def test_body_limit_sums_chunks_without_content_length() -> None:
    half = LIMIT // 2

    received, sent = await _run_body_limit(
        _http_scope(COMPLETION),
        [
            {"type": "http.request", "body": b"a" * half, "more_body": True},
            {"type": "http.request", "body": b"b" * half, "more_body": True},
            {"type": "http.request", "body": b"c", "more_body": False},
        ],
    )

    assert received == []
    assert _response(sent)[0] == 413


@pytest.mark.asyncio
async def test_body_limit_joins_chunks_up_to_the_limit_into_one_message() -> None:
    half = LIMIT // 2

    received, sent = await _run_body_limit(
        _http_scope(COMPLETION),
        [
            {"type": "http.request", "body": b"a" * half, "more_body": True},
            {"type": "http.request", "body": b"b" * half, "more_body": False},
        ],
    )

    assert received == [
        {
            "type": "http.request",
            "body": b"a" * half + b"b" * half,
            "more_body": False,
        }
    ]
    assert sent == []


@pytest.mark.asyncio
async def test_body_limit_hands_later_receives_to_the_original_receive() -> None:
    received: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        received.append(await receive())
        received.append(await receive())

    async def send(message: Message) -> None:
        raise AssertionError("must not respond")

    receive = _receive_from(
        [
            {"type": "http.request", "body": b"{}", "more_body": False},
            {"type": "http.disconnect"},
        ]
    )
    await RequestBodyLimitMiddleware(app)(
        _http_scope("/api/v1/agent/questions/stream", "POST"), receive, send
    )

    assert received == [
        {"type": "http.request", "body": b"{}", "more_body": False},
        {"type": "http.disconnect"},
    ]


@pytest.mark.asyncio
async def test_body_limit_stops_when_client_disconnects_before_body() -> None:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        raise AssertionError("must not be called")

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    await RequestBodyLimitMiddleware(app)(
        _http_scope(COMPLETION), _receive_from([{"type": "http.disconnect"}]), send
    )

    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", ["/api/v1/activities/batches", "/api/v1/activities/batches/legacy"]
)
async def test_body_limit_leaves_batch_posts_to_the_batch_limit(path: str) -> None:
    message = {"type": "http.request", "body": b"x" * 300 * 1024, "more_body": False}

    received, sent = await _run_body_limit(_http_scope(path, "POST"), [message])

    assert received == [message]
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", ["/api/v1/activities/batches", "/api/v1/activities/batches/legacy"]
)
async def test_body_limit_bounds_other_methods_on_batch_paths(path: str) -> None:
    received, sent = await _run_body_limit(
        _http_scope(path, "PUT"),
        [{"type": "http.request", "body": b"x" * 300 * 1024, "more_body": False}],
    )

    assert received == []
    status, _, body = _response(sent)
    assert status == 413
    assert body == TOO_LARGE_BODY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "cache_control"),
    [("/api/v1/agent/questions", b"no-store"), ("/api/v1/labels", None)],
)
async def test_body_limit_marks_only_agent_rejections_no_store(
    path: str, cache_control: bytes | None
) -> None:
    _, sent = await _run_body_limit(
        _http_scope(path, "POST"),
        [{"type": "http.request", "body": b"x" * (LIMIT + 1), "more_body": False}],
    )

    _, headers, _ = _response(sent)
    assert headers.get(b"cache-control") == cache_control


@pytest.mark.asyncio
async def test_body_limit_passes_lifespan_scope_through() -> None:
    seen: list[Scope] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope)

    async def receive() -> Message:
        raise AssertionError("must not receive")

    async def send(message: Message) -> None:
        raise AssertionError("must not respond")

    scope: Scope = {"type": "lifespan"}
    await RequestBodyLimitMiddleware(app)(scope, receive, send)

    assert seen == [scope]

import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Message

from mosemo.entrypoints.api.main import create_app

HTTP_METHODS = frozenset({"delete", "get", "patch", "post", "put"})
BATCH_OPERATIONS = frozenset(
    {
        ("post", "/api/v1/activities/batches"),
        ("post", "/api/v1/activities/batches/legacy"),
    }
)
OVER_LIMIT_BODY = b"x" * (256 * 1024 + 1)
TOO_LARGE = {
    "error": {
        "status": "REQUEST_BODY_TOO_LARGE",
        "code": 413,
        "message": "Request body is too large",
        "details": [],
    }
}


@pytest.fixture
def app() -> FastAPI:
    return create_app()


def _body_operations(app: FastAPI) -> list[tuple[str, str]]:
    return [
        (method, path)
        for path, path_item in app.openapi()["paths"].items()
        for method, operation in path_item.items()
        if method in HTTP_METHODS
        and "requestBody" in operation
        and (method, path) not in BATCH_OPERATIONS
    ]


def test_every_body_operation_rejects_an_over_limit_body(app: FastAPI) -> None:
    operations = _body_operations(app)
    assert operations

    # No lifespan, token, DB or path arguments: the limit answers first.
    client = TestClient(app)
    for method, path in operations:
        response = client.request(
            method,
            path,
            content=OVER_LIMIT_BODY,
            headers={"Content-Type": "application/json"},
        )

        assert response.status_code == 413, (method, path)
        assert response.json() == TOO_LARGE, (method, path)


def test_streamed_question_rejects_an_over_limit_body_as_json(app: FastAPI) -> None:
    response = TestClient(app).post(
        "/api/v1/agent/questions/stream",
        content=OVER_LIMIT_BODY,
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 413
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == TOO_LARGE


@pytest.mark.asyncio
async def test_rejected_kakao_callback_still_clears_its_query(app: FastAPI) -> None:
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/v1/auth/kakao/callback",
        "raw_path": b"/api/v1/auth/kakao/callback",
        "root_path": "",
        "query_string": b"code=secret&state=secret",
        "headers": [],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
    }
    messages = iter(
        [{"type": "http.request", "body": OVER_LIMIT_BODY, "more_body": False}]
    )
    sent: list[Message] = []
    query_at_start: list[bytes] = []

    async def receive() -> Message:
        return next(messages)

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            query_at_start.append(scope["query_string"])
        sent.append(message)

    await app(scope, receive, send)

    assert sent[0]["status"] == 413
    assert json.loads(sent[1]["body"]) == TOO_LARGE
    assert query_at_start == [b""]

import asyncio
from collections.abc import Awaitable, Callable

from starlette.types import Message, Receive, Scope, Send

from mosemo.entrypoints.api.exception_handlers import is_no_store_path
from mosemo.shared.errors import CommonErrorCode
from mosemo.shared.presentation.responses import error_response

SENSITIVE_QUERY_PATHS = frozenset({"/api/v1/auth/kakao/callback"})
BATCH_BODY_PATHS = frozenset(
    {"/api/v1/activities/batches", "/api/v1/activities/batches/legacy"}
)
REQUEST_BODY_LIMIT = 256 * 1024


def is_batch_body_request(method: str, path: str) -> bool:
    """The requests whose body BatchBodyLimitMiddleware bounds instead."""
    return method == "POST" and path in BATCH_BODY_PATHS


class RedactSensitiveQueryStringMiddleware:
    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] not in SENSITIVE_QUERY_PATHS:
            await self._app(scope, receive, send)
            return

        async def send_without_query_string(message: Message) -> None:
            if message["type"] == "http.response.start":
                scope["query_string"] = b""
            await send(message)

        await self._app(scope, receive, send_without_query_string)


class RequestBodyLimitMiddleware:
    """Bound the received body bytes of every request but the batches."""

    def __init__(
        self, app: Callable[..., Awaitable[None]], limit: int = REQUEST_BODY_LIMIT
    ) -> None:
        self._app = app
        self._limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or is_batch_body_request(
            scope["method"], scope["path"]
        ):
            await self._app(scope, receive, send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self._limit:
                await self._too_large(scope)(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        consumed = False

        async def bounded_receive() -> Message:
            nonlocal consumed
            if consumed:
                return await receive()
            consumed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self._app(scope, bounded_receive, send)

    @staticmethod
    def _too_large(scope: Scope) -> Callable[[Scope, Receive, Send], Awaitable[None]]:
        # Not routed, so the exception handlers' cache policy does not apply.
        headers = (
            {"Cache-Control": "no-store"} if is_no_store_path(scope["path"]) else None
        )
        return error_response(CommonErrorCode.REQUEST_BODY_TOO_LARGE, headers=headers)


class BatchBodyLimitMiddleware:
    """Bound bytes while receiving, including whitespace and the JSON envelope."""

    def __init__(
        self,
        app: Callable[..., Awaitable[None]],
        limit: int = 512 * 1024,
        admission_timeout: float = 10.0,
    ):
        if admission_timeout <= 0:
            raise ValueError("admission timeout must be positive")
        self._app = app
        self._limit = limit
        self._admission_timeout = admission_timeout

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not is_batch_body_request(
            scope["method"], scope["path"]
        ):
            await self._app(scope, receive, send)
            return
        from mosemo.observation.public import ObservationErrorCode
        from mosemo.shared.presentation.responses import error_response

        if scope["path"] == "/api/v1/activities/batches/legacy":
            await self._bounded_request(scope, receive, send)
            return

        response_started = False

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            async with asyncio.timeout(self._admission_timeout):
                await self._bounded_request(scope, receive, tracked_send)
        except TimeoutError:
            # Never attempt a second response after headers have been sent.
            if response_started:
                raise
            await error_response(
                ObservationErrorCode.ACTIVITY_DELIVERY_UNAVAILABLE,
                headers={"Retry-After": "1"},
            )(scope, receive, send)

    async def _bounded_request(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        from mosemo.observation.public import ObservationErrorCode
        from mosemo.shared.presentation.responses import error_response

        body = bytearray()
        try:
            async with asyncio.timeout(self._admission_timeout):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > self._limit:
                        await error_response(
                            ObservationErrorCode.ACTIVITY_BATCH_TOO_LARGE
                        )(scope, receive, send)
                        return
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        break
        except TimeoutError:
            await error_response(
                ObservationErrorCode.ACTIVITY_DELIVERY_UNAVAILABLE,
                headers={"Retry-After": "1"},
            )(scope, receive, send)
            return
        consumed = False

        async def bounded_receive() -> Message:
            nonlocal consumed
            if consumed:
                return await receive()
            consumed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self._app(scope, bounded_receive, send)

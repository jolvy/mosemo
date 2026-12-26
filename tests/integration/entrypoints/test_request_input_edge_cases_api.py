"""Every public API request input, one bad value at a time, ends without a
5xx (#522).

The inputs come from the test app's OpenAPI document: each leaf field of the
request body (nested objects, array items, every `oneOf` variant) and every
query, path, header, and cookie parameter. A case takes an operation's valid
base request, puts one bad value chosen by the leaf's type and format in one
leaf, and checks only that the response status is below 500. Cases that end in
a 5xx today are strict xfails in `EXPECTED_FAILURES`; #523 fixed and removed
the ones found when this test was added.

The app mounts `v1_api_router` with the exception handlers and the batch body
limit middleware. Kakao, the batch publisher, and the answer model are
in-process stand-ins: the agent routes of a test `AgentQuestions` are mounted
before `v1_api_router` and answer its agent operations. Base request times are
recent, inside the 24-hour activity acceptance window.
"""

import json
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from itertools import count
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx2
import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.agent.bootstrap import (
    AgentQuestions,
    AlwaysAllowUsagePolicy,
    QuestionSettings,
    create_activity_lookups,
)
from mosemo.entrypoints.api.activity_batches import (
    compose_messaging_app,
    get_batch_publisher,
)
from mosemo.entrypoints.api.config import ApiConfig
from mosemo.entrypoints.api.contexts import ANALYTICS
from mosemo.entrypoints.api.exception_handlers import register_exception_handlers
from mosemo.entrypoints.api.routes import v1_api_router
from mosemo.identity.bootstrap import Identity, create_account_directory
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.devices import Device
from mosemo.labels.bootstrap import create_label_catalog
from mosemo.labels.domain.labels import Label
from mosemo.observation.bootstrap import ActivityBatchRequest
from mosemo.observation.domain.activities import ActivityRecord
from mosemo.observation.domain.focus_sessions import FocusSession
from mosemo.observation.infrastructure.tables import activity_records, focus_sessions
from mosemo.platform.clock import utc_now
from mosemo.platform.database.engine import get_session
from mosemo.platform.messaging.config import BatchDeliveryConfig
from mosemo.platform.providers import get_event_dispatcher, get_http_client
from mosemo.platform.redis.client import create_redis_client
from mosemo.shared.presentation.current_account import get_current_account
from tests.support.agent import FakeAnswerModel, add_conversation
from tests.support.identity import (
    current_account_provider,
    delete_accounts,
    issue_access_token,
)

type Operation = tuple[str, str]
type Pointer = tuple[str | int, ...]

# -- the app under test ---------------------------------------------------------

# Module-scoped setup cannot take the function-scoped `api_config`; these are
# the same test settings.
API_CONFIG = ApiConfig(
    app_env="test",
    kakao={
        "REST_API_KEY": "test-rest-api-key",
        "CLIENT_SECRET": "test-client-secret",
        "REDIRECT_URI": "http://localhost:8000/api/v1/auth/kakao/callback",
    },
    auth={
        "JWT_SECRET_KEY": "test-jwt-secret-key-that-is-at-least-32-bytes",
        "MACOS_CALLBACK_URI": "com.example.mosemo:/auth/callback",
    },
    agent={"MODEL": "openai:fake-model"},
    redis_url="redis://localhost:6379/0",
)
IDENTITY_CONFIG = API_CONFIG.identity()
# Pointed at the test Redis when the module's world is prepared; creating it
# does not connect.
REDIS = Redis()
# Mounted first, its auth routes answer the auth operations of `v1_api_router`
# over the test Redis.
IDENTITY = Identity(
    dispatcher=get_event_dispatcher(),
    clock=utc_now,
    config=IDENTITY_CONFIG,
    redis_client=REDIS,
)
# Bound to the test database's engine when the module's world is prepared.
SESSIONS = async_sessionmaker[AsyncSession](expire_on_commit=False)
MODEL = FakeAnswerModel()
# Short stop pacing, as in tests/integration/agent/test_agent_api.py.
SETTINGS = QuestionSettings(
    answer_timeout=timedelta(seconds=30),
    stop_check_interval=timedelta(milliseconds=20),
    stop_wait=timedelta(milliseconds=500),
    stop_poll_interval=timedelta(milliseconds=20),
)
_ACCOUNTS = create_account_directory()
QUESTIONS = AgentQuestions(
    accounts=_ACCOUNTS,
    labels=create_label_catalog(),
    lookups=create_activity_lookups(
        accounts=_ACCOUNTS,
        lapses=ANALYTICS.period_lapses,
        stats=ANALYTICS.period_stats,
        clock=utc_now,
    ),
    sessions=SESSIONS,
    clock=utc_now,
)


class MemoryBatchPublisher:
    """The batch delivery port's stand-in: keeps the batches it accepted."""

    def __init__(self) -> None:
        self.batches: list[ActivityBatchRequest] = []

    async def publish(self, account_id: UUID, batch: ActivityBatchRequest) -> None:
        self.batches.append(batch)

    async def is_reachable(self) -> bool:
        return True


PUBLISHER = MemoryBatchPublisher()


def kakao_refuses(request: httpx2.Request) -> httpx2.Response:
    """Kakao's stand-in refuses every token exchange, so a callback with a
    code signs in no one and redirects with `authentication_failed`."""
    return httpx2.Response(400, json={"error": "invalid_grant"})


KAKAO = httpx2.AsyncClient(transport=httpx2.MockTransport(kakao_refuses))


async def session_override() -> AsyncIterator[AsyncSession]:
    async with SESSIONS() as session:
        yield session


def build_api() -> FastAPI:
    api = FastAPI()
    register_exception_handlers(api)
    # Mounted first, these routes answer the agent operations of
    # `v1_api_router` with the fake model and the test database.
    api.include_router(
        QUESTIONS.router(
            model=MODEL,
            usage=AlwaysAllowUsagePolicy(),
            settings=SETTINGS,
            dispatcher=get_event_dispatcher(),
        ),
        prefix="/api/v1/agent",
    )
    api.include_router(IDENTITY.auth_router(), prefix="/api/v1/auth", tags=["auth"])
    api.include_router(v1_api_router)
    api.dependency_overrides[get_session] = session_override
    api.dependency_overrides[get_current_account] = current_account_provider(
        IDENTITY_CONFIG
    )
    api.dependency_overrides[get_batch_publisher] = lambda: PUBLISHER
    api.dependency_overrides[get_http_client] = lambda: KAKAO
    return api


def operations(document: dict[str, Any]) -> set[Operation]:
    return {
        (method.upper(), path)
        for path, item in document["paths"].items()
        for method in item
    }


API = build_api()
with warnings.catch_warnings():
    # The stand-in agent and auth routes repeat the operation IDs of the
    # routes in `v1_api_router`, which they answer for.
    warnings.filterwarnings("ignore", "Duplicate Operation ID", UserWarning)
    OPENAPI = API.openapi()
SCHEMAS: dict[str, Any] = OPENAPI["components"]["schemas"]

# -- leaf fields of the OpenAPI request inputs ------------------------------------
#
# A leaf path names a field through the schema: `.` between object fields,
# `[]` for an array's items, and `{variant}` for a `oneOf` variant (its
# discriminator value). Parameters are leaves named by the parameter.


def resolve(schema: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in schema:
        schema = SCHEMAS[schema["$ref"].rsplit("/", 1)[-1]]
    return schema


def join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def variants(schema: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """A `oneOf` schema's variants, each labelled by its discriminator value."""
    labels = {ref: value for value, ref in schema["discriminator"]["mapping"].items()}
    return [(labels[variant["$ref"]], variant) for variant in schema["oneOf"]]


def not_null(schema: dict[str, Any]) -> dict[str, Any]:
    """An `anyOf`'s one non-null variant; `null` is neither a leaf nor a bad
    value."""
    (variant,) = [item for item in schema["anyOf"] if item.get("type") != "null"]
    return variant


def leaves(schema: dict[str, Any], path: str) -> Iterator[tuple[str, dict[str, Any]]]:
    schema = resolve(schema)
    if "oneOf" in schema:
        for label, variant in variants(schema):
            yield from leaves(variant, f"{path}{{{label}}}")
    elif "anyOf" in schema:
        yield from leaves(not_null(schema), path)
    elif schema.get("type") == "object":
        for name, child in schema["properties"].items():
            yield from leaves(child, join(path, name))
    elif schema.get("type") == "array":
        yield from leaves(schema["items"], f"{path}[]")
    else:
        yield path, schema


def located(
    schema: dict[str, Any], value: Any, path: str = "", pointer: Pointer = ()
) -> Iterator[tuple[str, Pointer]]:
    """The leaf paths that a JSON value fills, with where each one is."""
    schema = resolve(schema)
    if "oneOf" in schema:
        name = schema["discriminator"]["propertyName"]
        label, variant = next(
            (label, variant)
            for label, variant in variants(schema)
            if label == value[name]
        )
        yield from located(variant, value, f"{path}{{{label}}}", pointer)
    elif "anyOf" in schema:
        if value is not None:
            yield from located(not_null(schema), value, path, pointer)
    elif schema.get("type") == "object":
        for name, item in value.items():
            child = schema["properties"][name]
            yield from located(child, item, join(path, name), (*pointer, name))
    elif schema.get("type") == "array":
        for index, item in enumerate(value):
            yield from located(schema["items"], item, f"{path}[]", (*pointer, index))
    else:
        yield path, pointer


def request_leaves(operation: Operation) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """(location, leaf path, leaf schema) of an operation's request inputs.

    `Authorization` is the HTTP Bearer security scheme, not a parameter."""
    method, path = operation
    spec = OPENAPI["paths"][path][method.lower()]
    for parameter in spec.get("parameters", []):
        for leaf, schema in leaves(parameter["schema"], parameter["name"]):
            yield parameter["in"], leaf, schema
    if "requestBody" in spec:
        body = spec["requestBody"]["content"]["application/json"]["schema"]
        for leaf, schema in leaves(body, ""):
            yield "body", leaf, schema


# -- bad values by type and format -------------------------------------------------

NUL = "nul"
LONE_SURROGATE = "lone_surrogate"
NON_ASCII = "non_ascii"
# Long, yet inside httpx's 64 KiB URL component limit and well below #524's
# 256 KB body limit.
LONG_STRING_LENGTH = 16_384
BODY_LIMIT = 256 * 1024


@dataclass(frozen=True)
class BadValue:
    name: str
    make: Callable[[], Any]


def constant(name: str, value: Any) -> BadValue:
    return BadValue(name, lambda: value)


def string_values(schema: dict[str, Any]) -> list[BadValue]:
    """Strings, `pattern`/`minLength`/`maxLength` or not, get the same values."""
    length = schema.get("maxLength", LONG_STRING_LENGTH - 1) + 1
    assert length < BODY_LIMIT // 2, schema
    return [
        constant(NUL, "a\x00b"),
        constant(LONE_SURROGATE, "\ud800"),
        constant(NON_ASCII, "상태"),
        constant("empty", ""),
        constant("too_long", "a" * length),
    ]


def bound(value: float) -> int:
    return int(value)


def integer_values(schema: dict[str, Any]) -> list[BadValue]:
    values = [
        constant("string_5", "5"),
        constant("float_5", 5.0),
        constant("bool_true", True),
    ]
    if "minimum" in schema:
        values.append(constant("below_minimum", bound(schema["minimum"]) - 1))
    elif "exclusiveMinimum" in schema:
        values.append(constant("below_minimum", bound(schema["exclusiveMinimum"])))
    if "maximum" in schema:
        values.append(constant("above_maximum", bound(schema["maximum"]) + 1))
    elif "exclusiveMaximum" in schema:
        values.append(constant("above_maximum", bound(schema["exclusiveMaximum"])))
    values.append(constant("beyond_int64", 2**64))
    return values


DATE_TIME_VALUES = [
    constant("year_1", "0001-01-01T00:00:00Z"),
    constant("year_9999", "9999-12-31T23:59:59Z"),
    constant("digits", "1700000000"),
]
DATE_VALUES = [
    constant("year_1", "0001-01-01"),
    constant("year_9999", "9999-12-31"),
    constant("digits", "1700000000"),
]
UUID_VALUES = [
    BadValue("no_hyphens", lambda: uuid4().hex),
    constant("all_zero", "00000000-0000-0000-0000-000000000000"),
]
BOOLEAN_VALUES = [constant("string_true", "true"), constant("int_1", 1)]
# Allowed-value strings get one value, not the string values above.
NOT_ALLOWED = [constant("not_allowed", "not-an-allowed-value")]


def bad_values(schema: dict[str, Any]) -> list[BadValue] | None:
    """The bad values for a leaf's type and format; `None` when the table has
    none, which `test_every_leaf_type_has_bad_values` reports."""
    if "const" in schema or "enum" in schema:
        return NOT_ALLOWED
    match schema.get("type"), schema.get("format"):
        case "string", "date-time":
            return DATE_TIME_VALUES
        case "string", "date":
            return DATE_VALUES
        case "string", "uuid":
            return UUID_VALUES
        case "string", None:
            return string_values(schema)
        case "integer", None:
            return integer_values(schema)
        case "boolean", None:
            return BOOLEAN_VALUES
        case _:
            return None


# Values that the HTTP client cannot put in a location: header values are
# ASCII, cookies are sent as UTF-8 bytes, and a lone surrogate has no UTF-8
# encoding for the header, cookie, query, or path. A body sends it as the
# six ASCII characters `\ud800`. These cases are skipped with this reason.
UNSENDABLE: dict[str, set[str]] = {
    "header": {NON_ASCII, LONE_SURROGATE},
    "cookie": {LONE_SURROGATE},
    "query": {LONE_SURROGATE},
    "path": {LONE_SURROGATE},
}

# -- expected failures -----------------------------------------------------------
#
# Cases that end in a 5xx today, each a strict xfail. #523 fixed and removed
# the cases found when this test was added.

EXPECTED_FAILURES: dict[str, str] = {}

# -- base requests -----------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Call:
    """One request's inputs by location; `auth` replaces the shared account's
    Authorization header."""

    path: dict[str, str] = field(default_factory=dict)
    query: dict[str, str] = field(default_factory=dict)
    header: dict[str, str] = field(default_factory=dict)
    cookie: dict[str, str] = field(default_factory=dict)
    body: Any = None
    auth: str | None = None

    def with_value(self, location: str, pointer: Pointer, value: Any) -> Call:
        if location == "body":
            body = json.loads(json.dumps(self.body))
            target = body
            for key in pointer[:-1]:
                target = target[key]
            target[pointer[-1]] = value
            return replace(self, body=body)
        params = {**getattr(self, location), str(pointer[0]): parameter_text(value)}
        return replace(self, **{location: params})

    def pointers(self, location: str, leaf: str, operation: Operation) -> list[Pointer]:
        if location != "body":
            return [(leaf,)] if leaf in getattr(self, location) else []
        if self.body is None:
            return []
        return [
            pointer
            for path, pointer in located(body_schema(operation), self.body)
            if path == leaf
        ]


def parameter_text(value: Any) -> str:
    return json.dumps(value) if not isinstance(value, str) else value


def body_schema(operation: Operation) -> dict[str, Any]:
    method, path = operation
    spec = OPENAPI["paths"][path][method.lower()]
    return spec["requestBody"]["content"]["application/json"]["schema"]


def timestamp(moment: datetime) -> str:
    return f"{moment:%Y-%m-%dT%H:%M:%S.%f}Z"


@dataclass(kw_only=True)
class World:
    """What the module prepares once: the client, the shared account with its
    device, label, sessions, and observed segment."""

    client: httpx2.AsyncClient
    account_id: UUID
    device_id: UUID
    label_id: UUID
    open_session_id: str = ""
    finished_session_id: str = ""
    segments: list[str] = field(default_factory=list)
    day: str = ""
    accounts: list[UUID] = field(default_factory=list)
    sequences: Iterator[int] = field(default_factory=lambda: count(1))

    def bearer(self, account_id: UUID) -> str:
        token = issue_access_token(IDENTITY_CONFIG, account_id, utc_now())
        return f"Bearer {token}"

    async def new_account(self) -> UUID:
        async with SESSIONS() as session:
            account = Account(
                provider=AccountProvider.KAKAO, provider_subject=str(uuid4())
            )
            session.add(account)
            await session.commit()
        self.accounts.append(account.id)
        return account.id

    async def new_conversation(self) -> str:
        async with SESSIONS() as session:
            conversation_id = await add_conversation(session, self.account_id)
            await session.commit()
        return str(conversation_id)

    async def start_session(self, started_at: datetime) -> str:
        start = {
            "id": str(uuid4()),
            "deviceId": str(self.device_id),
            "startedAt": timestamp(started_at),
            "targetSeconds": 0,
        }
        response = await send(
            self, ("POST", "/api/v1/focus-sessions"), Call(body=start)
        )
        assert response.status_code == 201, response.text
        return start["id"]

    def segment(self, use: str) -> str:
        return self.segments[SEGMENT_USES.index(use)]

    async def segment_version(self, segment_id: str) -> str:
        response = await send(
            self,
            ("GET", "/api/v1/activities/segments/{segment_id}/label-state"),
            Call(path={"segment_id": segment_id}),
        )
        assert response.status_code == 200, response.text
        return response.json()["segmentVersion"]

    def record(self, observed_at: datetime, **fields: Any) -> dict[str, Any]:
        return {
            "eventId": str(uuid4()),
            "sequence": next(self.sequences),
            "observedAt": timestamp(observed_at),
            "timezoneId": "Asia/Seoul",
            "utcOffsetMinutes": 540,
            **fields,
        }

    async def drop_case_sessions(self) -> None:
        """Deletes the focus sessions a case made, so no case leans on what an
        earlier one left (such as #4's and #5's sessions)."""
        kept = [UUID(self.open_session_id), UUID(self.finished_session_id)]
        async with SESSIONS() as session:
            await session.execute(
                delete(FocusSession).where(
                    focus_sessions.c.account_id == self.account_id,
                    focus_sessions.c.id.not_in(kept),
                )
            )
            await session.commit()


async def send(world: World, operation: Operation, call: Call) -> httpx2.Response:
    method, path = operation
    url = path.format(
        **{key: quote(value, safe="") for key, value in call.path.items()}
    )
    headers = [
        (b"Authorization", (call.auth or world.bearer(world.account_id)).encode()),
        *((key.encode(), value.encode("ascii")) for key, value in call.header.items()),
    ]
    if call.cookie:
        cookie = "; ".join(f"{key}={value}" for key, value in call.cookie.items())
        headers.append((b"Cookie", cookie.encode("utf-8")))
    content = None
    if call.body is not None:
        # ASCII-escaped JSON carries a lone surrogate as `\ud800`.
        content = json.dumps(call.body).encode("ascii")
        assert len(content) < BODY_LIMIT
        headers.append((b"Content-Type", b"application/json"))
    return await world.client.request(
        method, url, params=call.query, headers=headers, content=content
    )


DETAILED_CAPTURED = {
    "kind": "detailed",
    "app": {
        "bundleId": {"status": "captured", "value": "com.example.editor"},
        "name": {"status": "captured", "value": "편집기"},
    },
    "window": {
        "status": "captured",
        "title": {
            "status": "captured",
            "value": "메모",
            "truncated": True,
            "originalByteLength": 120,
        },
    },
    "web": {
        "kind": "browser",
        "tabTitle": {
            "status": "captured",
            "value": "문서",
            "truncated": True,
            "originalByteLength": 60,
        },
        "url": {"status": "captured", "value": "https://example.com/docs"},
    },
}
DETAILED_ABSENT = {
    "kind": "detailed",
    "app": {"bundleId": {"status": "absent"}, "name": {"status": "absent"}},
    "window": {"status": "absent"},
    "web": {
        "kind": "browser",
        "tabTitle": {"status": "absent"},
        "url": {"status": "absent"},
    },
}
UNAVAILABLE = {"status": "unavailable", "reason": "권한 없음"}
DETAILED_UNAVAILABLE = {
    "kind": "detailed",
    "app": {"bundleId": UNAVAILABLE, "name": UNAVAILABLE},
    "window": UNAVAILABLE,
    "web": {"kind": "browser", "tabTitle": UNAVAILABLE, "url": UNAVAILABLE},
}
REDACTED = {"status": "redacted", "reason": "개인정보"}
DETAILED_REDACTED = {
    "kind": "detailed",
    "app": DETAILED_CAPTURED["app"],
    "window": {"status": "absent"},
    "web": {"kind": "browser", "tabTitle": REDACTED, "url": REDACTED},
}
DETAILED_NOT_BROWSER = {
    "kind": "detailed",
    "app": DETAILED_CAPTURED["app"],
    "window": {"status": "absent"},
    "web": {"kind": "not_applicable"},
}


# A batch confirmation cannot replace a stored selection with another one, so
# each confirming base request keeps to its own segment; the PUT replaces.
PUT_CONFIRMATION = "put confirmation"
BATCH_LABEL = "batch label"
BATCH_UNCLASSIFIED = "batch unclassified"
SEGMENT_USES = [PUT_CONFIRMATION, BATCH_LABEL, BATCH_UNCLASSIFIED]


async def no_input(world: World) -> Call:
    return Call()


async def own_account_deletion(world: World) -> Call:
    """Deleting the shared account would end every later case in a 401."""
    return Call(auth=world.bearer(await world.new_account()))


async def device_registration(world: World) -> Call:
    return Call(header={"Idempotency-Key": str(uuid4())})


async def activity_batch(world: World) -> Call:
    """One record of each context variant, then a collection state change."""
    observed_at = utc_now() - timedelta(minutes=1)
    contexts = [
        DETAILED_CAPTURED,
        DETAILED_ABSENT,
        DETAILED_UNAVAILABLE,
        DETAILED_REDACTED,
        DETAILED_NOT_BROWSER,
        {"kind": "opaque"},
    ]
    records = [
        world.record(
            observed_at + timedelta(seconds=index),
            recordType="activity_observation",
            context=context,
        )
        for index, context in enumerate(contexts)
    ]
    records[0]["focusSessionId"] = world.open_session_id
    records.append(
        world.record(
            observed_at + timedelta(seconds=len(contexts)),
            recordType="collection_state_changed",
            state="active",
            reason="수집 재개",
            focusSessionId=world.open_session_id,
        )
    )
    return Call(
        body={
            "batchId": str(uuid4()),
            "deviceId": str(world.device_id),
            "records": records,
        }
    )


def label_selection(world: World) -> dict[str, str]:
    return {"kind": "label", "labelId": str(world.label_id)}


async def label_confirmation(world: World) -> Call:
    segment_id = world.segment(PUT_CONFIRMATION)
    return Call(
        path={"segment_id": segment_id},
        body={
            "segmentVersion": await world.segment_version(segment_id),
            "selection": label_selection(world),
        },
    )


async def unclassified_confirmation(world: World) -> Call:
    segment_id = world.segment(PUT_CONFIRMATION)
    return Call(
        path={"segment_id": segment_id},
        body={
            "segmentVersion": await world.segment_version(segment_id),
            "selection": {"kind": "unclassified"},
        },
    )


async def label_confirmations(world: World) -> Call:
    segment_id = world.segment(BATCH_LABEL)
    item = {
        "segmentId": segment_id,
        "segmentVersion": await world.segment_version(segment_id),
        "selection": label_selection(world),
    }
    return Call(body={"items": [item]})


async def unclassified_confirmations(world: World) -> Call:
    segment_id = world.segment(BATCH_UNCLASSIFIED)
    item = {
        "segmentId": segment_id,
        "segmentVersion": await world.segment_version(segment_id),
        "selection": {"kind": "unclassified"},
    }
    return Call(body={"items": [item]})


async def segment(world: World) -> Call:
    return Call(path={"segment_id": world.segment(PUT_CONFIRMATION)})


async def day(world: World) -> Call:
    return Call(query={"date": world.day})


async def finished_session(world: World) -> Call:
    return Call(path={"focus_session_id": world.finished_session_id})


async def focus_session_start(world: World) -> Call:
    return Call(
        body={
            "id": str(uuid4()),
            "deviceId": str(world.device_id),
            "startedAt": timestamp(utc_now() - timedelta(minutes=10)),
            "targetSeconds": 1200,
        }
    )


async def focus_session_completion(world: World) -> Call:
    started_at = utc_now() - timedelta(minutes=10)
    session_id = await world.start_session(started_at)
    return Call(
        path={"focus_session_id": session_id},
        body={
            "endedAt": timestamp(started_at + timedelta(minutes=9)),
            "workSeconds": 480,
            "labelId": str(world.label_id),
            "description": "작업 메모",
            "pauses": [
                {
                    "startedAt": timestamp(started_at + timedelta(minutes=2)),
                    "endedAt": timestamp(started_at + timedelta(minutes=3)),
                }
            ],
        },
    )


async def question(world: World) -> Call:
    return Call(
        body={
            "id": str(uuid4()),
            "conversationId": await world.new_conversation(),
            "text": "언제 집중이 깨졌어?",
        }
    )


async def unknown_question(world: World) -> Call:
    return Call(path={"question_id": str(uuid4())})


async def conversation(world: World) -> Call:
    return Call(path={"conversation_id": await world.new_conversation()})


async def token_exchange(world: World) -> Call:
    return Call(
        body={
            "grantType": "authorization_code",
            "code": "no-such-code",
            "codeVerifier": "A" * 43,
        }
    )


async def session_refresh(world: World) -> Call:
    return Call(body={"refreshToken": f"{'a' * 43}.{'b' * 43}"})


async def kakao_login(world: World) -> Call:
    return Call(query={"code_challenge": "A" * 43, "code_challenge_method": "S256"})


OAUTH_COOKIES = {"kakao_oauth_state": "state", "kakao_oauth_pkce_challenge": "A" * 43}


async def kakao_callback(world: World) -> Call:
    return Call(query={"code": "kakao-code", "state": "state"}, cookie=OAUTH_COOKIES)


async def kakao_callback_error(world: World) -> Call:
    return Call(
        query={
            "state": "state",
            "error": "access_denied",
            "error_description": "사용자가 취소함",
        },
        cookie=OAUTH_COOKIES,
    )


@dataclass(frozen=True)
class BaseRequest:
    """A valid request; `business_error` is the documented 4xx `(status,
    error.status)` it ends in after validation, with `reason`."""

    build: Callable[[World], Awaitable[Call]]
    business_error: tuple[int, str] | None = None
    reason: str = ""


ANALYTICS_SESSION = "/api/v1/analytics/focus-sessions/{focus_session_id}"
CONVERSATION = "/api/v1/agent/conversations/{conversation_id}"
SEGMENT = "/api/v1/activities/segments/{segment_id}"
BASE_REQUESTS: dict[Operation, tuple[BaseRequest, ...]] = {
    ("DELETE", "/api/v1/accounts/me"): (BaseRequest(own_account_deletion),),
    ("GET", "/api/v1/accounts/me"): (BaseRequest(no_input),),
    ("POST", "/api/v1/activities/batches"): (BaseRequest(activity_batch),),
    ("POST", "/api/v1/activities/batches/legacy"): (BaseRequest(activity_batch),),
    ("POST", "/api/v1/activities/label-confirmations"): (
        BaseRequest(label_confirmations),
        BaseRequest(unclassified_confirmations),
    ),
    ("GET", "/api/v1/activities/label-timeline"): (BaseRequest(day),),
    ("PUT", f"{SEGMENT}/label-confirmation"): (
        BaseRequest(label_confirmation),
        BaseRequest(unclassified_confirmation),
    ),
    ("GET", f"{SEGMENT}/label-state"): (BaseRequest(segment),),
    ("GET", "/api/v1/activities/timeline"): (BaseRequest(day),),
    ("GET", "/api/v1/agent/conversations"): (BaseRequest(no_input),),
    ("DELETE", CONVERSATION): (BaseRequest(conversation),),
    ("GET", CONVERSATION): (BaseRequest(conversation),),
    ("POST", "/api/v1/agent/questions"): (BaseRequest(question),),
    ("POST", "/api/v1/agent/questions/stream"): (BaseRequest(question),),
    ("POST", "/api/v1/agent/questions/{question_id}/stop"): (
        # No question has the ID: the stop looks it up and answers 204.
        BaseRequest(unknown_question),
    ),
    ("GET", "/api/v1/analytics/daily-stats"): (BaseRequest(day),),
    ("GET", ANALYTICS_SESSION): (BaseRequest(finished_session),),
    ("GET", "/api/v1/auth/kakao/callback"): (
        BaseRequest(kakao_callback),
        BaseRequest(kakao_callback_error),
    ),
    ("GET", "/api/v1/auth/kakao/login"): (BaseRequest(kakao_login),),
    ("POST", "/api/v1/auth/logout"): (
        BaseRequest(
            no_input,
            (401, "AUTH_INVALID_ACCESS_TOKEN"),
            "the test provider's session ID is the account ID, which the "
            "session store does not hold",
        ),
    ),
    ("POST", "/api/v1/auth/refresh"): (
        BaseRequest(
            session_refresh,
            (401, "AUTH_INVALID_REFRESH_TOKEN"),
            "no login session has the token; the refresh looks it up after validation",
        ),
    ),
    ("POST", "/api/v1/auth/token"): (
        BaseRequest(
            token_exchange,
            (400, "AUTH_INVALID_AUTHORIZATION_CODE"),
            "no stored code matches; the exchange looks it up after validation",
        ),
    ),
    ("POST", "/api/v1/devices"): (BaseRequest(device_registration),),
    ("GET", "/api/v1/focus-sessions"): (BaseRequest(day),),
    ("POST", "/api/v1/focus-sessions"): (BaseRequest(focus_session_start),),
    ("PUT", "/api/v1/focus-sessions/{focus_session_id}/completion"): (
        BaseRequest(focus_session_completion),
    ),
    ("GET", "/api/v1/labels"): (BaseRequest(no_input),),
}

# -- follow-up requests ------------------------------------------------------------


async def complete_created_session(world: World, created: Call) -> Call:
    """Completes the session a creation case made, ending where it started."""
    return Call(
        path={"focus_session_id": created.body["id"]},
        body={
            "endedAt": created.body["startedAt"],
            "workSeconds": 0,
            "labelId": str(world.label_id),
        },
    )


# A creation case that ends in a 2xx sends its follow-up to the created
# resource; a 5xx there fails the creation case.
FOLLOW_UPS: dict[
    Operation, tuple[Operation, Callable[[World, Call], Awaitable[Call]]]
] = {
    ("POST", "/api/v1/focus-sessions"): (
        ("PUT", "/api/v1/focus-sessions/{focus_session_id}/completion"),
        complete_created_session,
    ),
}

# -- cases -------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    operation: Operation
    location: str
    leaf: str
    value: BadValue

    @property
    def id(self) -> str:
        method, path = self.operation
        return f"{method}:{path}:{self.location}:{self.leaf}:{self.value.name}"


def all_cases() -> list[Case]:
    return [
        Case(operation, location, leaf, value)
        for operation in sorted(operations(OPENAPI))
        for location, leaf, schema in request_leaves(operation)
        for value in bad_values(schema) or []
    ]


def case_param(case: Case) -> Any:
    marks: list[pytest.MarkDecorator] = []
    if case.value.name in UNSENDABLE.get(case.location, set()):
        marks.append(
            pytest.mark.skip(
                reason=f"the client cannot send {case.value.name} in a {case.location}"
            )
        )
    if case.id in EXPECTED_FAILURES:
        marks.append(
            pytest.mark.xfail(
                strict=True, raises=AssertionError, reason=EXPECTED_FAILURES[case.id]
            )
        )
    return pytest.param(case, id=case.id, marks=marks)


CASES = all_cases()

# -- the module's world -----------------------------------------------------------


async def prepare(world: World) -> None:
    """Starts an open session the records observe in and a finished one, and
    observes a segment for each use in `SEGMENT_USES`."""
    now = utc_now()
    world.open_session_id = await world.start_session(now - timedelta(hours=1))
    finished_at = now - timedelta(hours=3)
    world.finished_session_id = await world.start_session(finished_at)
    completed = await send(
        world,
        ("PUT", "/api/v1/focus-sessions/{focus_session_id}/completion"),
        Call(
            path={"focus_session_id": world.finished_session_id},
            body={
                "endedAt": timestamp(finished_at + timedelta(minutes=10)),
                "workSeconds": 600,
                "labelId": str(world.label_id),
            },
        ),
    )
    assert completed.status_code == 200, completed.text
    observed_at = now - timedelta(minutes=30)
    records = [
        world.record(
            observed_at + timedelta(minutes=minute),
            recordType="activity_observation",
            context={
                **DETAILED_NOT_BROWSER,
                "app": {
                    "bundleId": {"status": "captured", "value": f"com.example.{app}"},
                    "name": {"status": "captured", "value": app},
                },
            },
        )
        for minute, app in enumerate(["a", "a", "b", "b", "c", "c"])
    ]
    batch = {
        "batchId": str(uuid4()),
        "deviceId": str(world.device_id),
        "records": records,
    }
    stored = await send(
        world, ("POST", "/api/v1/activities/batches/legacy"), Call(body=batch)
    )
    assert stored.status_code == 200, stored.text
    async with SESSIONS() as session:
        account = await session.get(Account, world.account_id)
        assert account is not None
        zone = ZoneInfo(account.timezone.value)
    world.day = observed_at.astimezone(zone).date().isoformat()
    timeline = await send(
        world, ("GET", "/api/v1/activities/timeline"), Call(query={"date": world.day})
    )
    assert timeline.status_code == 200, timeline.text
    world.segments = [
        item["id"]
        for item in timeline.json()
        if item.get("context", {}).get("kind") == "detailed"
    ]
    assert len(world.segments) == len(SEGMENT_USES), timeline.text


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def world(
    integration_database_url: str, integration_redis_url: str
) -> AsyncIterator[World]:
    engine = create_async_engine(integration_database_url)
    SESSIONS.configure(bind=engine)
    REDIS.connection_pool = create_redis_client(integration_redis_url).connection_pool
    async with SESSIONS() as session:
        account = Account(provider=AccountProvider.KAKAO, provider_subject=str(uuid4()))
        session.add(account)
        await session.flush()
        device = Device(account_id=account.id, idempotency_key=uuid4())
        label = Label(account_id=account.id, display_name="입력 점검")
        session.add_all([device, label])
        await session.commit()
    accounts = [account.id]
    app = compose_messaging_app(API, BatchDeliveryConfig(enabled=False))
    try:
        async with (
            LifespanManager(app) as manager,
            httpx2.AsyncClient(
                # A 500 comes back as a response instead of the app's exception.
                transport=httpx2.ASGITransport(
                    app=manager.app, raise_app_exceptions=False
                ),
                base_url="http://testserver",
            ) as client,
        ):
            world = World(
                client=client,
                account_id=account.id,
                device_id=device.id,
                label_id=label.id,
                accounts=accounts,
            )
            await prepare(world)
            yield world
            await QUESTIONS.wait_for_answers()
    finally:
        await QUESTIONS.cancel_answers()
        async with SESSIONS() as session:
            await session.execute(
                delete(ActivityRecord).where(activity_records.c.device_id == device.id)
            )
            await session.execute(
                delete(FocusSession).where(focus_sessions.c.account_id.in_(accounts))
            )
            await session.execute(delete_accounts(*accounts))
            await session.commit()
        await KAKAO.aclose()
        await REDIS.aclose()
        await engine.dispose()


# -- tests -------------------------------------------------------------------------

AGENT_QUESTIONS = {
    ("POST", "/api/v1/agent/questions"),
    ("POST", "/api/v1/agent/questions/stream"),
}


def assert_not_5xx(case_id: str, response: httpx2.Response) -> None:
    assert response.status_code < 500, (case_id, response.status_code, response.text)


def test_the_operations_are_those_of_v1_api_router() -> None:
    v1_only = FastAPI()
    v1_only.include_router(v1_api_router)
    assert operations(OPENAPI) == operations(v1_only.openapi())


def test_base_requests_are_those_of_the_operations() -> None:
    assert set(BASE_REQUESTS) == operations(OPENAPI)


def test_every_leaf_type_has_bad_values() -> None:
    missing = [
        (operation, location, leaf, schema)
        for operation in sorted(operations(OPENAPI))
        for location, leaf, schema in request_leaves(operation)
        if not bad_values(schema)
    ]
    assert missing == []


def test_expected_failures_are_generated_cases() -> None:
    """An entry names a case that runs: not a typo, a stale ID, or a skip."""
    sent = {
        case.id
        for case in CASES
        if case.value.name not in UNSENDABLE.get(case.location, set())
    }
    assert set(EXPECTED_FAILURES) - sent == set()


@pytest.mark.asyncio(loop_scope="module")
async def test_every_leaf_is_in_a_base_request(world: World) -> None:
    try:
        for operation, base_requests in BASE_REQUESTS.items():
            calls = [await base.build(world) for base in base_requests]
            missing = [
                (location, leaf)
                for location, leaf, _ in request_leaves(operation)
                if not any(call.pointers(location, leaf, operation) for call in calls)
            ]
            assert missing == [], operation
    finally:
        await world.drop_case_sessions()


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize(
    ("operation", "base"),
    [
        pytest.param(operation, base, id=f"{operation[0]}:{operation[1]}:{index}")
        for operation, base_requests in BASE_REQUESTS.items()
        for index, base in enumerate(base_requests)
    ],
)
async def test_base_request_reaches_processing(
    world: World, operation: Operation, base: BaseRequest
) -> None:
    asked = len(MODEL.requests)
    try:
        response = await send(world, operation, await base.build(world))
        if base.business_error is None:
            assert 200 <= response.status_code < 400, response.text
        else:
            assert (
                response.status_code,
                response.json()["error"]["status"],
            ) == base.business_error, response.text
        if operation in AGENT_QUESTIONS:
            await QUESTIONS.wait_for_answers()
            # The stand-in routes, not the import-time agent, answered.
            assert len(MODEL.requests) == asked + 1
    finally:
        await world.drop_case_sessions()


async def base_call(world: World, case: Case) -> tuple[Call, Pointer]:
    """The first base request of the case's operation that fills its leaf."""
    for base in BASE_REQUESTS[case.operation]:
        call = await base.build(world)
        pointers = call.pointers(case.location, case.leaf, case.operation)
        if pointers:
            return call, pointers[0]
    raise LookupError(case.id)


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("case", [case_param(case) for case in CASES])
async def test_a_bad_value_ends_without_a_5xx(world: World, case: Case) -> None:
    try:
        call, pointer = await base_call(world, case)
        bad = call.with_value(case.location, pointer, case.value.make())
        response = await send(world, case.operation, bad)
        assert_not_5xx(case.id, response)
        if response.is_success and case.operation in FOLLOW_UPS:
            operation, follow_up = FOLLOW_UPS[case.operation]
            followed = await send(world, operation, await follow_up(world, bad))
            assert_not_5xx(f"{case.id} -> {operation}", followed)
    finally:
        await world.drop_case_sessions()

"""The agent API over HTTP against PostgreSQL and the real activity lookup,
with the answer model port replaced by `FakeAnswerModel` (#431).

The router comes from agent `bootstrap.py`'s assembly object and is mounted
on a small FastAPI app. Times are minutes from 2026-11-03 00:00 Seoul; the
clock reads 11-10 00:00 Seoul.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import date, timedelta
from time import perf_counter
from typing import Any
from uuid import UUID, uuid4

import httpx2
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.application.usage import UsagePolicy
from mosemo.agent.bootstrap import (
    AgentQuestions,
    AlwaysAllowUsagePolicy,
    QuestionSettings,
    create_activity_lookups,
)
from mosemo.agent.domain.activity_queries import (
    PeriodArgument,
    PeriodKind,
    TargetTransitionsArguments,
    UsageArguments,
)
from mosemo.agent.domain.answers import (
    ActivityQueryRunners,
    AnswerDraft,
    AnswerModelError,
    AnswerModelFailure,
    AnswerRequest,
    AnswerTextListener,
    AnswerUsage,
)
from mosemo.agent.domain.evidence import evidence_to_json
from mosemo.agent.infrastructure.conversations import QuestionStopQuery
from mosemo.agent.infrastructure.tables import (
    agent_answer_records,
    agent_conversations,
    agent_questions,
)
from mosemo.entrypoints.api.exception_handlers import register_exception_handlers
from mosemo.identity.bootstrap import IdentityConfig, create_account_directory
from mosemo.labels.bootstrap import create_label_catalog
from mosemo.platform.clock import utc_now
from mosemo.platform.database.engine import get_session
from mosemo.shared.presentation.current_account import get_current_account
from tests.support.agent import (
    ANSWER_TEXT,
    AnswerCall,
    AnswerScript,
    FakeAnswerModel,
    Gate,
    StreamEvent,
    stream_events,
)
from tests.support.analytics_batch import BatchWorld
from tests.support.analytics_sources import SourceSeed, detailed
from tests.support.identity import (
    current_account_provider,
    issue_access_token,
)

pytestmark = pytest.mark.asyncio

DAY = 1440
# The stop pacing is short: the job checks every 20 ms, a stop request polls
# every 20 ms and waits half a second.
SETTINGS = QuestionSettings(
    answer_timeout=timedelta(seconds=30),
    stop_check_interval=timedelta(milliseconds=20),
    stop_wait=timedelta(milliseconds=500),
    stop_poll_interval=timedelta(milliseconds=20),
)
WEEK = PeriodArgument(
    kind=PeriodKind.CUSTOM, start=date(2026, 11, 3), end=date(2026, 11, 5)
)
EDITOR = detailed("com.example.editor", name="Editor")
NOTES = detailed("com.example.notes", name="Notes")
QUESTIONS = "/api/v1/agent/questions"
STREAM = "/api/v1/agent/questions/stream"
CONVERSATIONS = "/api/v1/agent/conversations"


class DenyingPolicy(UsagePolicy):
    async def allows(self, db_session: AsyncSession, account_id: UUID) -> bool:
        return False

    async def record_usage(self, db_session: AsyncSession, usage: AnswerUsage) -> None:
        raise AssertionError("a denied question has no usage")


def agent_app(
    world: BatchWorld,
    identity_config: IdentityConfig,
    questions: AgentQuestions,
    *,
    model: FakeAnswerModel,
    usage: UsagePolicy,
    settings: QuestionSettings,
) -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(
        questions.router(
            model=model,
            usage=usage,
            settings=settings,
            dispatcher=world.dispatcher,
        ),
        prefix="/api/v1/agent",
    )

    async def session_override() -> AsyncIterator[AsyncSession]:
        async with world.factory() as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_current_account] = current_account_provider(
        identity_config
    )
    return app


def bearer(config: IdentityConfig, account_id: UUID) -> dict[str, str]:
    token = issue_access_token(config, account_id, utc_now())
    return {"Authorization": f"Bearer {token}"}


@dataclass
class AgentApi:
    app: FastAPI
    client: httpx2.AsyncClient
    model: FakeAnswerModel
    headers: dict[str, str]
    questions: AgentQuestions

    async def ask(
        self,
        text: str = "코딩할 때 뭐가 집중을 깨?",
        *,
        question_id: UUID | None = None,
        conversation_id: UUID | str | None = None,
        headers: dict[str, str] | None = None,
        path: str = QUESTIONS,
    ) -> httpx2.Response:
        return await self.client.post(
            path,
            headers=headers or self.headers,
            json={
                "id": str(question_id or uuid4()),
                "conversationId": (
                    None if conversation_id is None else str(conversation_id)
                ),
                "text": text,
            },
        )

    async def stream(
        self,
        text: str = "코딩할 때 뭐가 집중을 깨?",
        *,
        question_id: UUID | None = None,
        conversation_id: UUID | str | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx2.Response:
        """A streamed question, read to its end."""
        return await self.ask(
            text,
            question_id=question_id,
            conversation_id=conversation_id,
            headers=headers,
            path=STREAM,
        )

    async def stop(
        self, question_id: UUID | str, *, headers: dict[str, str] | None = None
    ) -> httpx2.Response:
        return await self.client.post(
            f"{QUESTIONS}/{question_id}/stop", headers=headers or self.headers
        )

    async def conversations(self) -> httpx2.Response:
        return await self.client.get(CONVERSATIONS, headers=self.headers)

    async def conversation(self, conversation_id: UUID | str) -> httpx2.Response:
        return await self.client.get(
            f"{CONVERSATIONS}/{conversation_id}", headers=self.headers
        )

    async def delete(self, conversation_id: UUID | str) -> httpx2.Response:
        return await self.client.delete(
            f"{CONVERSATIONS}/{conversation_id}", headers=self.headers
        )


type MakeApi = Callable[..., Any]


@pytest_asyncio.fixture
async def make_api(
    world: BatchWorld, identity_config: IdentityConfig
) -> AsyncIterator[MakeApi]:
    """Builds an app for an account; apps built here share the database."""
    async with AsyncExitStack() as stack:

        async def make(
            seed: SourceSeed,
            *,
            model: FakeAnswerModel | None = None,
            usage: UsagePolicy | None = None,
            settings: QuestionSettings = SETTINGS,
        ) -> AgentApi:
            model = model or FakeAnswerModel()
            accounts = create_account_directory()
            questions = AgentQuestions(
                accounts=accounts,
                labels=create_label_catalog(),
                lookups=create_activity_lookups(
                    accounts=accounts,
                    lapses=world.analytics.period_lapses,
                    stats=world.analytics.period_stats,
                    clock=world.clock,
                ),
                sessions=world.factory,
                clock=world.clock,
            )
            app = agent_app(
                world,
                identity_config,
                questions,
                model=model,
                usage=usage or AlwaysAllowUsagePolicy(),
                settings=settings,
            )
            client = await stack.enter_async_context(
                httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=app),
                    base_url="http://testserver",
                )
            )
            return AgentApi(
                app=app,
                client=client,
                model=model,
                headers=bearer(identity_config, seed.account_id),
                questions=questions,
            )

        yield make


def error_status(response: httpx2.Response) -> tuple[int, str]:
    """The error and its status; an agent error is not stored either."""
    assert response.headers["Cache-Control"] == "no-store"
    return response.status_code, response.json()["error"]["status"]


def ok(response: httpx2.Response, status: int = 200) -> Any:
    assert response.status_code == status, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json() if status != 204 else None


async def answer_records(world: BatchWorld, account_id: UUID) -> int:
    async with world.factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(agent_answer_records)
            .where(agent_answer_records.c.account_id == account_id)
        )
    return count or 0


async def seed_usage(
    world: BatchWorld, app: dict[str, Any], minutes: int
) -> SourceSeed:
    seed = await world.account()
    async with world.seeding(seed) as s:
        s.activity(DAY, DAY + minutes, app)
    return seed


async def read_usage(call: AnswerCall) -> str:
    await call.usage(UsageArguments(period=WEEK))
    return ANSWER_TEXT


# -- asking and reading ----------------------------------------------------------


async def test_a_new_conversation_is_listed_with_the_first_question_as_title(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """AC-9101."""
    seed = await world.account()
    api = await make_api(seed)
    question_id = uuid4()

    body = ok(await api.ask("이번 주 집중은?", question_id=question_id))

    assert body["id"] == str(question_id)
    assert body["text"] == "이번 주 집중은?"
    assert body["askedAt"] == "2026-11-09T15:00:00Z"
    assert body["answer"] == {
        "text": ANSWER_TEXT,
        "stopped": False,
        "insufficientEvidence": False,
        "evidence": [],
    }
    assert ok(await api.conversations()) == [
        {
            "id": body["conversationId"],
            "title": "이번 주 집중은?",
            "createdAt": "2026-11-09T15:00:00Z",
            "lastAskedAt": "2026-11-09T15:00:00Z",
        }
    ]


async def test_a_resend_returns_the_stored_answer_and_a_different_text_conflicts(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """AC-9102."""
    seed = await world.account()
    api = await make_api(seed)
    question_id = uuid4()
    first = ok(await api.ask("질문", question_id=question_id))

    again = ok(await api.ask("질문", question_id=question_id))
    followed = ok(
        await api.ask(
            "질문", question_id=question_id, conversation_id=first["conversationId"]
        )
    )
    conflict = await api.ask("다른 질문", question_id=question_id)

    assert again == first
    assert followed == first
    assert len(api.model.requests) == 1
    assert error_status(conflict) == (409, "AGENT_QUESTION_CONFLICT")


async def test_a_conversation_making_an_answer_is_busy(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """AC-9103."""
    seed = await world.account()
    api = await make_api(seed)
    conversation_id = ok(await api.ask("처음"))["conversationId"]
    waiting, release = asyncio.Event(), asyncio.Event()

    async def slow(call: AnswerCall) -> str:
        waiting.set()
        await release.wait()
        return "늦은 답변입니다."

    api.model.script = slow
    question_id = uuid4()
    making = asyncio.create_task(
        api.ask("둘째", question_id=question_id, conversation_id=conversation_id)
    )
    await waiting.wait()

    other = await api.ask("셋째", conversation_id=conversation_id)
    resent = await api.ask(
        "둘째", question_id=question_id, conversation_id=conversation_id
    )
    deleted = await api.delete(conversation_id)
    release.set()
    answered = ok(await making)
    stored = ok(
        await api.ask("둘째", question_id=question_id, conversation_id=conversation_id)
    )

    assert error_status(other) == (409, "AGENT_CONVERSATION_BUSY")
    assert error_status(resent) == (409, "AGENT_CONVERSATION_BUSY")
    assert error_status(deleted) == (409, "AGENT_CONVERSATION_BUSY")
    assert answered["answer"]["text"] == "늦은 답변입니다."
    assert stored == answered
    assert len(api.model.requests) == 2


async def test_missing_deleted_and_other_accounts_conversations_are_not_found(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """AC-9104, AC-9012."""
    seed = await world.account()
    other = await world.account()
    api = await make_api(seed)
    other_api = await make_api(other)
    others = ok(await other_api.ask("남의 대화"))["conversationId"]
    deleted = ok(await api.ask("지울 대화"))["conversationId"]
    ok(await api.delete(deleted), 204)
    calls = len(api.model.requests)

    for conversation_id in (uuid4(), deleted, others):
        assert error_status(await api.conversation(conversation_id)) == (
            404,
            "AGENT_CONVERSATION_NOT_FOUND",
        )
        assert error_status(await api.delete(conversation_id)) == (
            404,
            "AGENT_CONVERSATION_NOT_FOUND",
        )
        assert error_status(await api.ask(conversation_id=conversation_id)) == (
            404,
            "AGENT_CONVERSATION_NOT_FOUND",
        )

    assert len(api.model.requests) == calls
    assert len(ok(await other_api.conversation(others))["questions"]) == 1


async def test_an_accounts_evidence_has_no_value_of_another_account(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """AC-9012: both accounts have sessions of their own apps."""
    seed = await seed_usage(world, EDITOR, 30)
    other = await seed_usage(world, NOTES, 20)
    api = await make_api(seed, model=FakeAnswerModel(read_usage))
    other_api = await make_api(other, model=FakeAnswerModel(read_usage))

    mine = ok(await api.ask())["answer"]["evidence"]
    theirs = ok(await other_api.ask())["answer"]["evidence"]

    assert [app["bundleId"] for app in mine[0]["apps"]] == ["com.example.editor"]
    assert mine[0]["observedUs"] == 30 * 60_000_000
    assert [app["bundleId"] for app in theirs[0]["apps"]] == ["com.example.notes"]
    assert "com.example.notes" not in json.dumps(mine)


async def test_a_denying_usage_policy_is_payment_required(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """AC-9105."""
    seed = await world.account()
    api = await make_api(seed, usage=DenyingPolicy())

    response = await api.ask()

    assert error_status(response) == (402, "AGENT_USAGE_DENIED")
    assert api.model.requests == []
    assert ok(await api.conversations()) == []


async def test_a_model_error_is_unavailable_and_the_resend_answers(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """AC-9106."""
    seed = await world.account()
    api = await make_api(seed)

    async def broken(call: AnswerCall) -> str:
        raise AnswerModelError(AnswerModelFailure.MODEL_ERROR)

    api.model.script = broken
    question_id = uuid4()
    failed = await api.ask(question_id=question_id)
    api.model.script = read_usage
    answered = await api.ask(question_id=question_id)

    assert error_status(failed) == (503, "AGENT_ANSWER_UNAVAILABLE")
    assert ok(answered)["id"] == str(question_id)
    assert await answer_records(world, seed.account_id) == 2


async def test_switched_off_questions_are_unavailable_and_conversations_still_work(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """AC-9113, AC-9027."""
    seed = await world.account()
    conversation_id = ok(await (await make_api(seed)).ask())["conversationId"]
    api = await make_api(
        seed,
        settings=QuestionSettings(
            questions_enabled=False, answer_timeout=SETTINGS.answer_timeout
        ),
    )

    refused = await api.ask(conversation_id=conversation_id)
    listed = ok(await api.conversations())
    shown = ok(await api.conversation(conversation_id))
    ok(await api.delete(conversation_id), 204)

    assert error_status(refused) == (503, "AGENT_ANSWER_UNAVAILABLE")
    assert api.model.requests == []
    assert [item["id"] for item in listed] == [conversation_id]
    assert len(shown["questions"]) == 1


@pytest.mark.parametrize("text", ["", "   \n\t", "가" * 2_001])
async def test_an_empty_blank_or_too_long_text_is_invalid(
    world: BatchWorld, make_api: MakeApi, text: str
) -> None:
    """AC-9107."""
    seed = await world.account()
    api = await make_api(seed)

    response = await api.ask(text)

    assert error_status(response) == (422, "INVALID_ARGUMENT")
    assert response.json()["error"]["details"][0]["loc"] == ["body", "text"]
    assert api.model.requests == []


@pytest.mark.parametrize("path", [QUESTIONS, f"{QUESTIONS}/stream"])
async def test_a_text_with_nul_is_invalid(
    world: BatchWorld, make_api: MakeApi, path: str
) -> None:
    seed = await world.account()
    api = await make_api(seed)

    response = await api.ask("코딩\0집중", path=path)

    assert error_status(response) == (422, "INVALID_ARGUMENT")
    assert response.json()["error"]["details"][0]["loc"] == ["body", "text"]
    assert api.model.requests == []


async def test_a_text_of_2000_characters_is_accepted(
    world: BatchWorld, make_api: MakeApi
) -> None:
    seed = await world.account()
    api = await make_api(seed)

    assert ok(await api.ask("가" * 2_000))["text"] == "가" * 2_000


async def test_a_conversation_shows_its_stored_answers_in_order(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """AC-9110: the evidence is the one made at answer time, even after the
    source changes."""
    seed = await seed_usage(world, EDITOR, 30)
    api = await make_api(seed, model=FakeAnswerModel(read_usage))
    first = ok(await api.ask("첫 질문"))
    conversation_id = first["conversationId"]
    world.clock.advance(timedelta(minutes=1))
    second = ok(await api.ask("둘째 질문", conversation_id=conversation_id))

    shown = ok(await api.conversation(conversation_id))
    async with world.seeding(seed) as s:
        s.activity(DAY + 60, DAY + 90, NOTES)
    shown_later = ok(await api.conversation(conversation_id))
    fresh = ok(await api.ask("새 질문"))

    assert shown == {
        "id": conversation_id,
        "title": "첫 질문",
        "createdAt": first["askedAt"],
        "questions": [first, second],
    }
    assert shown_later == shown
    assert [q["answer"]["stopped"] for q in shown["questions"]] == [False, False]
    assert fresh["answer"]["evidence"] != first["answer"]["evidence"]


async def test_the_conversation_asked_last_is_listed_first(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """AC-9111."""
    seed = await world.account()
    api = await make_api(seed)
    older = ok(await api.ask("먼저"))["conversationId"]
    world.clock.advance(timedelta(minutes=1))
    newer = ok(await api.ask("나중"))["conversationId"]
    before = [item["id"] for item in ok(await api.conversations())]
    world.clock.advance(timedelta(minutes=1))

    ok(await api.ask("이어서", conversation_id=older))

    after = ok(await api.conversations())
    assert before == [newer, older]
    assert [item["id"] for item in after] == [older, newer]
    assert after[0]["lastAskedAt"] == "2026-11-09T15:02:00Z"
    assert after[0]["createdAt"] == "2026-11-09T15:00:00Z"


async def test_deleting_a_conversation_keeps_the_answer_records(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """AC-9011, AC-9023."""
    seed = await world.account()
    api = await make_api(seed)
    conversation_id = ok(await api.ask())["conversationId"]
    ok(await api.ask("이어서", conversation_id=conversation_id))
    records = await answer_records(world, seed.account_id)

    response = await api.delete(conversation_id)

    ok(response, 204)
    assert response.content == b""
    assert ok(await api.conversations()) == []
    assert error_status(await api.conversation(conversation_id)) == (
        404,
        "AGENT_CONVERSATION_NOT_FOUND",
    )
    assert records == 2
    assert await answer_records(world, seed.account_id) == records


async def test_an_answer_is_stored_after_the_client_disconnects(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-9, AC-9120: the ASGI app gets `http.disconnect` while the model is
    waiting; the answer job still ends and stores the answer."""
    seed = await world.account()
    api = await make_api(seed)
    waiting, release = asyncio.Event(), asyncio.Event()

    async def slow(call: AnswerCall) -> str:
        waiting.set()
        await release.wait()
        return "끊긴 뒤의 답변입니다."

    api.model.script = slow
    question_id = uuid4()
    body = json.dumps(
        {"id": str(question_id), "conversationId": None, "text": "끊어도 돼?"}
    ).encode()
    messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    messages.put_nowait({"type": "http.request", "body": body, "more_body": False})
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": QUESTIONS,
        "raw_path": QUESTIONS.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"authorization", api.headers["Authorization"].encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    request = asyncio.create_task(api.app(scope, messages.get, send))
    await waiting.wait()
    messages.put_nowait({"type": "http.disconnect"})
    await asyncio.sleep(0.1)
    release.set()
    await api.questions.wait_for_answers()

    resent = ok(await api.ask("끊어도 돼?", question_id=question_id))
    assert resent["answer"]["text"] == "끊긴 뒤의 답변입니다."
    assert ok(await api.conversation(resent["conversationId"]))["questions"] == [resent]
    assert len(api.model.requests) == 1
    await request
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 200


class UsageLedgerDownError(Exception):
    pass


class FailingLedgerPolicy(UsagePolicy):
    """Allows every question but fails when handed the usage."""

    async def allows(self, db_session: AsyncSession, account_id: UUID) -> bool:
        return True

    async def record_usage(self, db_session: AsyncSession, usage: AnswerUsage) -> None:
        raise UsageLedgerDownError(f"cannot record {ANSWER_TEXT}")


def running_answer_jobs() -> list[asyncio.Task[Any]]:
    return [
        task
        for task in asyncio.all_tasks()
        if getattr(task.get_coro(), "__qualname__", None) == "AnswerJob.run"
    ]


async def test_an_error_in_the_finish_is_unavailable_and_logged_by_type(
    world: BatchWorld, make_api: MakeApi, mosemo_logs: pytest.LogCaptureFixture
) -> None:
    """TC-19 case A: the usage policy fails while the answer is attached."""
    seed = await world.account()
    api = await make_api(seed, usage=FailingLedgerPolicy())
    question_text = "마무리가 실패하면?"

    response = await api.ask(question_text)

    assert error_status(response) == (503, "AGENT_ANSWER_UNAVAILABLE")
    async with world.factory() as session:
        statuses = list(
            await session.scalars(
                select(agent_questions.c.status).where(
                    agent_questions.c.account_id == seed.account_id
                )
            )
        )
    # The finish rolled back; the acceptance is left to expire.
    assert statuses == ["pending"]
    assert await answer_records(world, seed.account_id) == 0
    errors = [entry for entry in mosemo_logs.records if entry.levelname == "ERROR"]
    assert [entry.__dict__.get("error_code") for entry in errors] == [
        "UsageLedgerDownError"
    ]
    for entry in mosemo_logs.records:
        line = f"{entry.getMessage()} {entry.__dict__}"
        assert question_text not in line
        assert ANSWER_TEXT not in line
    assert running_answer_jobs() == []


async def test_cancelled_answer_jobs_end_and_the_acceptance_expires(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """ADR 0019: the API process cancels its answer jobs when it stops."""
    seed = await world.account()
    api = await make_api(seed)
    conversation_id = ok(await api.ask("처음"))["conversationId"]
    waiting = asyncio.Event()

    async def never(call: AnswerCall) -> str:
        waiting.set()
        await asyncio.Event().wait()
        return "도달하지 않음"

    api.model.script = never
    making = asyncio.create_task(api.ask("둘째", conversation_id=conversation_id))
    await waiting.wait()

    await api.questions.cancel_answers()

    assert running_answer_jobs() == []
    assert error_status(await making) == (503, "AGENT_ANSWER_UNAVAILABLE")
    api.model.script = read_usage
    busy = await api.ask("셋째", conversation_id=conversation_id)
    assert error_status(busy) == (409, "AGENT_CONVERSATION_BUSY")
    world.clock.advance(SETTINGS.acceptance_expiry + timedelta(seconds=1))
    following = ok(await api.ask("셋째", conversation_id=conversation_id))
    assert following["conversationId"] == conversation_id
    assert following["answer"]["text"] == ANSWER_TEXT


async def test_an_invalid_token_keeps_its_response_and_is_not_stored(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """Authentication failures keep the existing 401 and its challenge."""
    seed = await world.account()
    api = await make_api(seed)

    response = await api.client.get(
        CONVERSATIONS, headers={"Authorization": "Bearer not-a-token"}
    )

    assert error_status(response) == (401, "AUTH_INVALID_ACCESS_TOKEN")
    assert response.headers["WWW-Authenticate"] == "Bearer"


async def test_a_deleted_account_keeps_its_response_and_is_not_stored(
    world: BatchWorld, make_api: MakeApi
) -> None:
    seed = await world.account()
    api = await make_api(seed)
    await world.delete_account(seed)

    for response in (
        await api.ask(),
        await api.conversations(),
        await api.conversation(uuid4()),
        await api.delete(uuid4()),
    ):
        assert error_status(response) == (401, "AUTH_INVALID_ACCESS_TOKEN")
        assert response.headers["WWW-Authenticate"] == "Bearer"
    assert api.model.requests == []


# -- streamed questions ------------------------------------------------------------


def streamed(response: httpx2.Response) -> list[StreamEvent]:
    """The events of an opened stream, which is not stored either."""
    assert response.status_code == 200, response.text
    assert response.headers["Content-Type"].startswith("text/event-stream")
    assert "no-store" in response.headers["Cache-Control"]
    return stream_events(response.text.splitlines())


def names(events: list[StreamEvent]) -> list[str]:
    return [event.name for event in events]


def refused(response: httpx2.Response) -> tuple[int, str]:
    """A refusal before the acceptance opens no stream."""
    assert not response.headers["Content-Type"].startswith("text/event-stream")
    return error_status(response)


UNAVAILABLE = {
    "error": {
        "status": "AGENT_ANSWER_UNAVAILABLE",
        "code": 503,
        "message": "Answer unavailable",
        "details": [],
    }
}


async def usage_then_three_pieces(call: AnswerCall) -> str:
    await call.usage(UsageArguments(period=WEEK))
    call.say("코딩 세션의 ", "이탈은 ", "오후에 많았습니다.")
    return call.told


async def two_queries(call: AnswerCall) -> str:
    await call.usage(UsageArguments(period=WEEK))
    await call.target_transitions(TargetTransitionsArguments(period=WEEK))
    call.say(ANSWER_TEXT)
    return call.told


async def test_a_streamed_question_tells_its_evidence_and_text_then_is_done(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-1, AC-9114, AC-9115: a new conversation's question."""
    seed = await seed_usage(world, EDITOR, 30)
    api = await make_api(seed, model=FakeAnswerModel(usage_then_three_pieces))
    question_id = uuid4()

    events = streamed(await api.stream("이번 주 집중은?", question_id=question_id))

    assert names(events) == ["accepted", "evidence", "text", "text", "text", "done"]
    accepted, evidence, *texts, done = events
    body = done.data
    assert accepted.data == {
        "id": str(question_id),
        "conversationId": body["conversationId"],
        "askedAt": "2026-11-09T15:00:00Z",
    }
    assert body["id"] == str(question_id)
    assert body["text"] == "이번 주 집중은?"
    assert "".join(text.data["delta"] for text in texts) == body["answer"]["text"]
    assert body["answer"]["text"] == "코딩 세션의 이탈은 오후에 많았습니다."
    assert body["answer"]["stopped"] is False
    assert body["answer"]["evidence"] == [evidence.data]
    assert evidence.data["kind"] == "usage"
    assert evidence.data["observedUs"] == 30 * 60_000_000
    shown = ok(await api.conversation(body["conversationId"]))
    assert shown["questions"] == [body]


async def test_a_streamed_follow_up_keeps_its_conversation(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """AC-9115: a follow-up's acceptance names the conversation asked in."""
    seed = await world.account()
    api = await make_api(seed)
    conversation_id = ok(await api.ask("처음"))["conversationId"]

    events = streamed(await api.stream("이어서", conversation_id=conversation_id))

    assert names(events) == ["accepted", "done"]
    assert events[0].data["conversationId"] == conversation_id
    assert events[1].data["conversationId"] == conversation_id


async def test_streamed_evidence_comes_in_query_order_as_asked_at_once(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-1, AC-9030: the stream's answer is the one asked at once."""
    seed = await seed_usage(world, EDITOR, 30)
    api = await make_api(seed, model=FakeAnswerModel(two_queries))

    events = streamed(await api.stream())
    at_once = ok(await api.ask())

    assert names(events) == ["accepted", "evidence", "evidence", "text", "done"]
    evidence = [event.data for event in events if event.name == "evidence"]
    assert [item["kind"] for item in evidence] == ["usage", "targetTransitions"]
    assert events[-1].data["answer"]["evidence"] == evidence
    assert events[-1].data["answer"] == at_once["answer"]


async def test_text_before_a_query_is_rolled_back(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-2, AC-9116: the model writes, calls a query, then writes the answer."""
    seed = await seed_usage(world, EDITOR, 30)

    async def look_first(call: AnswerCall) -> str:
        call.say("지난 주를 ", "살펴볼게요.")
        call.roll_back()
        await call.usage(UsageArguments(period=WEEK))
        call.say(ANSWER_TEXT)
        return call.told

    api = await make_api(seed, model=FakeAnswerModel(look_first))

    events = streamed(await api.stream())

    assert names(events) == [
        "accepted",
        "text",
        "text",
        "textRollback",
        "evidence",
        "text",
        "done",
    ]
    assert events[3].data == {}
    assert events[5].data == {"delta": ANSWER_TEXT}
    assert events[-1].data["answer"]["text"] == ANSWER_TEXT


async def test_refusals_before_the_acceptance_open_no_stream(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-3, AC-9117: in order 402, 503, 404, 409, 422, 409 and 401 (an
    invalid token, then none), none calling the model."""
    seed = await world.account()
    api = await make_api(seed)
    switched_off = await make_api(
        seed,
        settings=QuestionSettings(
            questions_enabled=False, answer_timeout=SETTINGS.answer_timeout
        ),
    )
    denying = await make_api(seed, usage=DenyingPolicy())
    answered_id = uuid4()
    ok(await api.ask("저장된 질문", question_id=answered_id))
    busy_id = ok(await api.ask("처음"))["conversationId"]
    gate = Gate()

    async def held(call: AnswerCall) -> str:
        await gate.wait()
        return ANSWER_TEXT

    api.model.script = held
    making = asyncio.create_task(api.ask("둘째", conversation_id=busy_id))
    await gate.reached.wait()
    calls = len(api.model.requests)

    responses = [
        await denying.stream(),
        await switched_off.stream(),
        await api.stream(conversation_id=uuid4()),
        await api.stream("셋째", conversation_id=busy_id),
        await api.stream(""),
        await api.stream("다른 질문", question_id=answered_id),
        await api.stream(headers={"Authorization": "Bearer not-a-token"}),
        await api.client.post(
            STREAM, json={"id": str(uuid4()), "conversationId": None, "text": "집중?"}
        ),
    ]
    gate.open()
    ok(await making)

    assert [refused(response) for response in responses] == [
        (402, "AGENT_USAGE_DENIED"),
        (503, "AGENT_ANSWER_UNAVAILABLE"),
        (404, "AGENT_CONVERSATION_NOT_FOUND"),
        (409, "AGENT_CONVERSATION_BUSY"),
        (422, "INVALID_ARGUMENT"),
        (409, "AGENT_QUESTION_CONFLICT"),
        (401, "AUTH_INVALID_ACCESS_TOKEN"),
        (401, "AUTH_INVALID_ACCESS_TOKEN"),
    ]
    assert len(api.model.requests) == calls
    assert denying.model.requests == []
    assert switched_off.model.requests == []


async def test_a_deleted_accounts_streamed_question_is_unauthorized(
    world: BatchWorld, make_api: MakeApi
) -> None:
    seed = await world.account()
    api = await make_api(seed)
    await world.delete_account(seed)

    response = await api.stream()

    assert refused(response) == (401, "AUTH_INVALID_ACCESS_TOKEN")
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert api.model.requests == []


async def test_a_model_error_ends_the_stream_with_an_error_and_the_resend_answers(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-4, AC-9118, AC-9036."""
    seed = await world.account()

    async def broken(call: AnswerCall) -> str:
        call.say("오후에 ")
        raise AnswerModelError(AnswerModelFailure.MODEL_ERROR)

    api = await make_api(seed, model=FakeAnswerModel(broken))
    question_id = uuid4()

    failed = streamed(await api.stream(question_id=question_id))
    listed = ok(await api.conversations())
    api.model.script = usage_then_three_pieces
    again = streamed(await api.stream(question_id=question_id))

    assert names(failed) == ["accepted", "text", "error"]
    assert failed[-1].data == UNAVAILABLE
    assert listed == []
    assert names(again)[0] == "accepted"
    assert names(again)[-1] == "done"
    assert again[-1].data["id"] == str(question_id)
    assert len(api.model.requests) == 2


async def test_a_resend_of_an_answered_question_is_only_done(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-5, AC-9119: whichever question API sent it first."""
    seed = await world.account()
    api = await make_api(seed)
    streamed_id, asked_id = uuid4(), uuid4()
    first = streamed(await api.stream("스트림으로", question_id=streamed_id))[-1].data
    asked = ok(await api.ask("한 번에", question_id=asked_id))
    calls = len(api.model.requests)

    resent = streamed(await api.stream("스트림으로", question_id=streamed_id))
    at_once = ok(await api.ask("스트림으로", question_id=streamed_id))
    asked_again = streamed(await api.stream("한 번에", question_id=asked_id))

    assert names(resent) == ["done"]
    assert resent[0].data == first
    assert at_once == first
    assert names(asked_again) == ["done"]
    assert asked_again[0].data == asked
    assert len(api.model.requests) == calls


async def test_a_streamed_answer_is_stored_after_the_client_disconnects(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-6, AC-9120, AC-9035: the ASGI app gets `http.disconnect` after the
    first `text`; the answer job still ends and stores the answer."""
    seed = await world.account()
    gate = Gate()

    async def held(call: AnswerCall) -> str:
        call.say("끊긴 뒤의 ")
        await gate.wait()
        call.say("답변입니다.")
        return call.told

    api = await make_api(seed, model=FakeAnswerModel(held))
    question_id = uuid4()
    body = json.dumps(
        {"id": str(question_id), "conversationId": None, "text": "끊어도 돼?"}
    ).encode()
    messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    messages.put_nowait({"type": "http.request", "body": body, "more_body": False})
    sent: list[dict[str, Any]] = []
    told_text = asyncio.Event()

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if b"event: text" in message.get("body", b""):
            told_text.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": STREAM,
        "raw_path": STREAM.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"authorization", api.headers["Authorization"].encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    request = asyncio.create_task(api.app(scope, messages.get, send))
    await asyncio.wait_for(told_text.wait(), timeout=20)
    messages.put_nowait({"type": "http.disconnect"})
    await asyncio.wait_for(request, timeout=20)

    making = await api.stream("끊어도 돼?", question_id=question_id)
    gate.open()
    await api.questions.wait_for_answers()
    resent = streamed(await api.stream("끊어도 돼?", question_id=question_id))

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 200
    assert refused(making) == (409, "AGENT_CONVERSATION_BUSY")
    assert names(resent) == ["done"]
    answer = resent[0].data["answer"]
    assert answer["text"] == "끊긴 뒤의 답변입니다."
    assert answer["stopped"] is False
    assert len(api.model.requests) == 1


async def test_an_error_in_the_finish_ends_the_stream_with_an_error(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-19 case A: the usage policy fails while the answer is attached."""
    seed = await world.account()
    api = await make_api(seed, usage=FailingLedgerPolicy())

    events = streamed(await api.stream("마무리가 실패하면?"))

    assert names(events) == ["accepted", "error"]
    assert events[-1].data == UNAVAILABLE
    assert running_answer_jobs() == []


# -- answer stop --------------------------------------------------------------------


def stopping_after(*pieces: str, gate: Gate) -> Callable[[AnswerCall], Any]:
    """A model that runs the usage query, tells `pieces` and waits at `gate`."""

    async def script(call: AnswerCall) -> str:
        await call.usage(UsageArguments(period=WEEK))
        call.say(*pieces)
        await gate.wait()
        return "끝까지 만든 답변입니다."

    return script


async def account_rows(world: BatchWorld, account_id: UUID) -> tuple[int, int]:
    """The account's question rows and conversation rows."""
    async with world.factory() as session:
        questions = await session.scalar(
            select(func.count())
            .select_from(agent_questions)
            .where(agent_questions.c.account_id == account_id)
        )
        conversations = await session.scalar(
            select(func.count())
            .select_from(agent_conversations)
            .where(agent_conversations.c.account_id == account_id)
        )
    return questions or 0, conversations or 0


async def test_a_stop_after_text_saves_the_stopped_answer(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-7, AC-9121, AC-9032, AC-9034: the stream ends with the same body and
    the next question gets the stopped text and evidence."""
    seed = await seed_usage(world, EDITOR, 30)
    gate = Gate()
    api = await make_api(
        seed,
        model=FakeAnswerModel(stopping_after("오후에 ", "많았습니다.", gate=gate)),
    )
    question_id = uuid4()
    making = asyncio.create_task(api.stream("이번 주 집중은?", question_id=question_id))
    await asyncio.wait_for(gate.reached.wait(), timeout=20)

    body = ok(await api.stop(question_id))
    events = streamed(await making)
    shown = ok(await api.conversation(body["conversationId"]))
    api.model.script = just_answer_text
    ok(await api.ask("다음은?", conversation_id=body["conversationId"]))

    assert body["id"] == str(question_id)
    assert body["answer"]["stopped"] is True
    assert body["answer"]["text"] == "오후에 많았습니다."
    [evidence] = body["answer"]["evidence"]
    assert evidence["kind"] == "usage"
    assert names(events) == ["accepted", "evidence", "text", "text", "done"]
    assert events[-1].data == body
    assert shown["questions"] == [body]
    [prior] = api.model.requests[-1].prior_turns
    assert prior.answer == "오후에 많았습니다."
    assert [evidence_to_json(item) for item in prior.evidence] == [evidence]


async def just_answer_text(call: AnswerCall) -> str:
    return ANSWER_TEXT


async def test_a_stop_before_text_keeps_no_question_or_conversation(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-8, AC-9122, AC-9033: a new conversation's first question."""
    seed = await seed_usage(world, EDITOR, 30)
    gate = Gate()
    api = await make_api(seed, model=FakeAnswerModel(stopping_after(gate=gate)))
    question_id = uuid4()
    making = asyncio.create_task(api.stream(question_id=question_id))
    await asyncio.wait_for(gate.reached.wait(), timeout=20)

    stopped = await api.stop(question_id)
    events = streamed(await making)
    again = await api.stop(question_id)

    ok(stopped, 204)
    assert stopped.content == b""
    assert names(events) == ["accepted", "evidence", "cancelled"]
    assert events[-1].data == {"id": str(question_id)}
    assert await account_rows(world, seed.account_id) == (0, 0)
    ok(again, 204)


async def test_a_stop_of_a_saved_missing_or_others_question(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-9, AC-9123, AC-9126."""
    seed = await world.account()
    other_seed = await world.account()
    api = await make_api(seed)
    other = await make_api(other_seed)
    question_id, others_id = uuid4(), uuid4()
    saved = ok(await api.ask("저장된 질문", question_id=question_id))
    others = ok(await other.ask("다른 계정 질문", question_id=others_id))
    switched_off = await make_api(
        seed,
        settings=QuestionSettings(
            questions_enabled=False, answer_timeout=SETTINGS.answer_timeout
        ),
    )
    denying = await make_api(seed, usage=DenyingPolicy())

    stopped = ok(await api.stop(question_id))
    missing = await api.stop(uuid4())
    not_mine = await api.stop(others_id)
    invalid = await api.stop("not-a-uuid")
    responses = [
        ok(await switched_off.stop(question_id)),
        ok(await denying.stop(question_id)),
    ]
    no_token = await api.stop(question_id, headers={"Authorization": "Bearer bad"})
    await world.delete_account(seed)
    deleted = await api.stop(question_id)

    assert stopped == saved
    assert stopped["answer"]["stopped"] is False
    assert responses == [saved, saved]
    ok(missing, 204)
    ok(not_mine, 204)
    assert ok(await other.ask("다른 계정 질문", question_id=others_id)) == others
    assert error_status(invalid) == (422, "INVALID_ARGUMENT")
    assert error_status(no_token) == (401, "AUTH_INVALID_ACCESS_TOKEN")
    assert error_status(deleted) == (401, "AUTH_INVALID_ACCESS_TOKEN")
    assert len(api.model.requests) == 1


async def test_a_question_asked_at_once_can_be_stopped(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-10, AC-9125, and TC-5, AC-9124: the stopped answer's resend."""
    seed = await seed_usage(world, EDITOR, 30)
    gate = Gate()
    api = await make_api(
        seed, model=FakeAnswerModel(stopping_after("오후에 많았습니다.", gate=gate))
    )
    with_text, without_text = uuid4(), uuid4()

    making = asyncio.create_task(api.ask("문장 뒤 중단", question_id=with_text))
    await asyncio.wait_for(gate.reached.wait(), timeout=20)
    stopped = ok(await api.stop(with_text))
    answered = ok(await making)
    calls = len(api.model.requests)
    resent = ok(await api.ask("문장 뒤 중단", question_id=with_text))
    resent_stream = streamed(await api.stream("문장 뒤 중단", question_id=with_text))

    gate = Gate()
    api.model.script = stopping_after(gate=gate)
    making = asyncio.create_task(api.ask("문장 전 중단", question_id=without_text))
    await asyncio.wait_for(gate.reached.wait(), timeout=20)
    cancelled = await api.stop(without_text)
    unavailable = await making

    assert answered == stopped
    assert answered["answer"]["stopped"] is True
    assert answered["answer"]["text"] == "오후에 많았습니다."
    assert resent == stopped
    assert names(resent_stream) == ["done"]
    assert resent_stream[0].data == stopped
    assert len(api.model.requests) == calls + 1
    ok(cancelled, 204)
    assert error_status(unavailable) == (503, "AGENT_ANSWER_UNAVAILABLE")


async def test_a_stop_without_an_answer_job_drops_the_question_after_the_wait(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-11 first case, AC-9127: a pending row no answer job makes."""
    seed = await world.account()
    api = await make_api(seed)
    conversation_id = ok(await api.ask("처음"))["conversationId"]
    question_id = uuid4()
    async with world.factory() as session, session.begin():
        await session.execute(
            insert(agent_questions).values(
                account_id=seed.account_id,
                id=question_id,
                conversation_id=UUID(conversation_id),
                text="남은 질문",
                status="pending",
                accepted_at=world.clock(),
            )
        )
    busy = await api.ask("막힌 질문", conversation_id=conversation_id)

    stopped = await api.stop(question_id)
    next_question = await api.ask("다음 질문", conversation_id=conversation_id)

    assert error_status(busy) == (409, "AGENT_CONVERSATION_BUSY")
    ok(stopped, 204)
    assert ok(next_question)["conversationId"] == conversation_id
    assert await account_rows(world, seed.account_id) == (2, 1)


# -- answer stop on the failure paths -------------------------------------------


class CountingUsagePolicy(UsagePolicy):
    def __init__(self) -> None:
        self.usages: list[AnswerUsage] = []

    async def allows(self, db_session: AsyncSession, account_id: UUID) -> bool:
        return True

    async def record_usage(self, db_session: AsyncSession, usage: AnswerUsage) -> None:
        self.usages.append(usage)


class LateStopModel(FakeAnswerModel):
    """Takes the stop signal but ends only once `late` is set."""

    def __init__(self, script: AnswerScript, *, late: asyncio.Event) -> None:
        super().__init__(script)
        self.late = late

    async def answer(
        self,
        request: AnswerRequest,
        *,
        queries: ActivityQueryRunners,
        on_text: AnswerTextListener,
        stop: asyncio.Event,
    ) -> AnswerDraft:
        draft = await super().answer(
            request, queries=queries, on_text=on_text, stop=stop
        )
        await asyncio.wait_for(self.late.wait(), timeout=20)
        return draft


async def record_outcomes(world: BatchWorld, account_id: UUID) -> list[str]:
    async with world.factory() as session:
        outcomes = await session.scalars(
            select(agent_answer_records.c.outcome).where(
                agent_answer_records.c.account_id == account_id
            )
        )
        return sorted(outcomes)


async def test_an_answer_ending_after_the_stop_wait_is_dropped_as_stopped(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-11 second case: the stop request drops the acceptance after its
    wait; the late answer is not stored, the stream is cancelled, and the
    usage of the text written is handed over."""
    seed = await seed_usage(world, EDITOR, 30)
    gate, late = Gate(), asyncio.Event()
    policy = CountingUsagePolicy()
    api = await make_api(
        seed,
        model=LateStopModel(stopping_after("오후에 ", gate=gate), late=late),
        usage=policy,
    )
    question_id = uuid4()
    making = asyncio.create_task(api.stream(question_id=question_id))
    await asyncio.wait_for(gate.reached.wait(), timeout=20)

    stopped = await api.stop(question_id)
    rows_after_the_wait = await account_rows(world, seed.account_id)
    late.set()
    events = streamed(await making)

    ok(stopped, 204)
    assert rows_after_the_wait == (0, 0)
    assert names(events) == ["accepted", "evidence", "text", "cancelled"]
    assert events[-1].data == {"id": str(question_id)}
    assert await account_rows(world, seed.account_id) == (0, 0)
    assert await record_outcomes(world, seed.account_id) == ["stopped"]
    assert [(usage.input_tokens, usage.output_tokens) for usage in policy.usages] == [
        (120, 30)
    ]


async def test_a_failed_stop_check_read_is_logged_and_the_answer_is_done(
    world: BatchWorld,
    make_api: MakeApi,
    monkeypatch: pytest.MonkeyPatch,
    mosemo_logs: pytest.LogCaptureFixture,
) -> None:
    """TC-19 case B: the first stop check read fails; the job reads again at
    the next interval and the answer is made and stored."""
    seed = await world.account()
    read_stop = QuestionStopQuery.stop_requested
    reads = 0
    read_again = asyncio.Event()

    async def failing_once(
        self: QuestionStopQuery, db_session: AsyncSession, **kwargs: Any
    ) -> bool:
        nonlocal reads
        reads += 1
        if reads == 1:
            raise ConnectionResetError("connection lost")
        read_again.set()
        return await read_stop(self, db_session, **kwargs)

    monkeypatch.setattr(QuestionStopQuery, "stop_requested", failing_once)

    async def after_a_second_read(call: AnswerCall) -> str:
        call.say(ANSWER_TEXT)
        await asyncio.wait_for(read_again.wait(), timeout=20)
        return call.told

    api = await make_api(seed, model=FakeAnswerModel(after_a_second_read))

    events = streamed(await api.stream("확인이 실패하면?"))

    assert names(events) == ["accepted", "text", "done"]
    body = events[-1].data
    assert body["answer"]["text"] == ANSWER_TEXT
    assert body["answer"]["stopped"] is False
    assert ok(await api.conversation(body["conversationId"]))["questions"] == [body]
    assert await record_outcomes(world, seed.account_id) == ["answered"]
    warnings = [entry for entry in mosemo_logs.records if entry.levelname == "WARNING"]
    assert [entry.__dict__.get("error_code") for entry in warnings] == [
        "ConnectionResetError"
    ]
    for entry in mosemo_logs.records:
        line = f"{entry.getMessage()} {entry.__dict__}"
        assert "확인이 실패하면?" not in line
        assert ANSWER_TEXT not in line


async def pg_sleep_running(world: BatchWorld) -> None:
    """Returns once a `pg_sleep` query is running on the server."""
    while True:
        async with world.factory() as session:
            running = await session.scalar(
                select(func.count())
                .select_from(text("pg_stat_activity"))
                .where(
                    text("state = 'active'"),
                    text("query LIKE 'SELECT pg_sleep%'"),
                )
            )
        if running:
            return
        await asyncio.sleep(0.01)


async def test_a_stop_cancels_a_running_lookup_query_and_the_conversation_goes_on(
    world: BatchWorld, make_api: MakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TC-20: the period aggregate read runs `pg_sleep(5)` on the lookup
    session; the stop waits longer than that, yet the cancelled query lets the
    stop end within 2.5 seconds and the next question be answered."""
    seed = await world.account()
    settings = QuestionSettings(
        answer_timeout=timedelta(seconds=30),
        stop_check_interval=timedelta(milliseconds=20),
        stop_wait=timedelta(seconds=10),
        stop_poll_interval=timedelta(milliseconds=20),
    )
    api = await make_api(seed, settings=settings)
    conversation_id = ok(await api.ask("처음"))["conversationId"]

    async def sleeping(
        db_session: AsyncSession, *_args: object, **_kwargs: object
    ) -> None:
        await db_session.execute(text("SELECT pg_sleep(5)"))

    monkeypatch.setattr(world.analytics.period_stats, "usage", sleeping)
    api.model.script = read_usage
    question_id = uuid4()
    making = asyncio.create_task(
        api.stream(question_id=question_id, conversation_id=conversation_id)
    )
    await asyncio.wait_for(pg_sleep_running(world), timeout=20)

    started = perf_counter()
    stopped = await api.stop(question_id)
    took = perf_counter() - started
    events = streamed(await asyncio.wait_for(making, timeout=20))
    monkeypatch.undo()
    api.model.script = just_answer_text
    following = ok(await api.ask("다음", conversation_id=conversation_id))

    ok(stopped, 204)
    assert took < 2.5
    assert names(events) == ["accepted", "cancelled"]
    async with world.factory() as session:
        kept = await session.scalar(
            select(func.count())
            .select_from(agent_questions)
            .where(agent_questions.c.id == question_id)
        )
    assert kept == 0
    assert following["conversationId"] == conversation_id
    assert following["answer"]["text"] == ANSWER_TEXT
    assert await record_outcomes(world, seed.account_id) == [
        "answered",
        "answered",
        "stopped",
    ]


async def test_an_answer_asked_at_once_ending_after_the_stop_wait_is_unavailable(
    world: BatchWorld, make_api: MakeApi
) -> None:
    """TC-11 second case asked at once: the same drop answers 503."""
    seed = await seed_usage(world, EDITOR, 30)
    gate, late = Gate(), asyncio.Event()
    policy = CountingUsagePolicy()
    api = await make_api(
        seed,
        model=LateStopModel(stopping_after("오후에 ", gate=gate), late=late),
        usage=policy,
    )
    question_id = uuid4()
    making = asyncio.create_task(api.ask(question_id=question_id))
    await asyncio.wait_for(gate.reached.wait(), timeout=20)

    stopped = await api.stop(question_id)
    late.set()
    response = await making

    ok(stopped, 204)
    assert error_status(response) == (503, "AGENT_ANSWER_UNAVAILABLE")
    assert await account_rows(world, seed.account_id) == (0, 0)
    assert await record_outcomes(world, seed.account_id) == ["stopped"]
    assert len(policy.usages) == 1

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
from typing import Any
from uuid import UUID, uuid4

import httpx2
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import func, select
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
    UsageArguments,
)
from mosemo.agent.domain.answers import (
    AnswerModelError,
    AnswerModelFailure,
    AnswerUsage,
)
from mosemo.agent.infrastructure.tables import agent_answer_records, agent_questions
from mosemo.entrypoints.api.exception_handlers import register_exception_handlers
from mosemo.identity.bootstrap import IdentityConfig, create_account_directory
from mosemo.labels.bootstrap import create_label_catalog
from mosemo.platform.clock import utc_now
from mosemo.platform.database.engine import get_session
from mosemo.shared.presentation.current_account import get_current_account
from tests.support.agent import ANSWER_TEXT, AnswerCall, FakeAnswerModel
from tests.support.analytics_batch import BatchWorld
from tests.support.analytics_sources import SourceSeed, detailed
from tests.support.identity import current_account_provider, token_service

pytestmark = pytest.mark.asyncio

DAY = 1440
SETTINGS = QuestionSettings(answer_timeout=timedelta(seconds=30))
WEEK = PeriodArgument(
    kind=PeriodKind.CUSTOM, start=date(2026, 11, 3), end=date(2026, 11, 5)
)
EDITOR = detailed("com.example.editor", name="Editor")
NOTES = detailed("com.example.notes", name="Notes")
QUESTIONS = "/api/v1/agent/questions"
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
    token = token_service(config).issue_access_token(account_id, now=utc_now())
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
    ) -> httpx2.Response:
        return await self.client.post(
            QUESTIONS,
            headers=headers or self.headers,
            json={
                "id": str(question_id or uuid4()),
                "conversationId": (
                    None if conversation_id is None else str(conversation_id)
                ),
                "text": text,
            },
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

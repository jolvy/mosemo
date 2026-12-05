"""E2E: asking the activity agent and managing the conversation (activity agent
PRD 「사용자와 사용자 시나리오」).

The API runs as a process started by the fixture with `AGENT_MODEL=test`
(PydanticAI's test model), and every request goes over real HTTP. The account
is created in the database and its access token is issued with the test JWT
key instead of Kakao. The test model fills the lookups with fixed arguments,
so only statuses and the response shape are checked, not evidence numbers.
A streamed question is read line by line as it comes.
"""

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import httpx2
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from mosemo.identity.bootstrap import IdentityConfig
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.platform.clock import utc_now
from tests.support.agent import stream_events
from tests.support.e2e import E2eSystem
from tests.support.identity import token_service

QUESTIONS = "/api/v1/agent/questions"
STREAM = "/api/v1/agent/questions/stream"
CONVERSATIONS = "/api/v1/agent/conversations"


@pytest_asyncio.fixture
async def client(
    e2e_system: E2eSystem, e2e_database_url: str, identity_config: IdentityConfig
) -> AsyncIterator[httpx2.AsyncClient]:
    engine = create_async_engine(e2e_database_url)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        account = Account(
            provider=AccountProvider.KAKAO, provider_subject=f"e2e-{uuid4()}"
        )
        session.add(account)
        await session.commit()
    token = token_service(identity_config).issue_access_token(account.id, now=utc_now())
    async with httpx2.AsyncClient(
        base_url=e2e_system.base_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    ) as client:
        yield client
    await engine.dispose()


async def call(
    client: httpx2.AsyncClient, method: str, path: str, status: int = 200, **kwargs
) -> httpx2.Response:
    response = await client.request(method, path, **kwargs)
    assert response.status_code == status, response.text
    return response


async def ask(
    client: httpx2.AsyncClient, text: str, conversation_id: str | None
) -> dict[str, Any]:
    response = await call(
        client,
        "POST",
        QUESTIONS,
        json={"id": str(uuid4()), "conversationId": conversation_id, "text": text},
    )
    return response.json()


@pytest.mark.asyncio
async def test_ask_follow_up_list_get_and_delete_a_conversation(
    client: httpx2.AsyncClient,
) -> None:
    # 1. A question in a new conversation.
    first = await ask(client, "코딩할 때 뭐가 집중을 깨?", None)
    assert {"id", "conversationId", "text", "askedAt", "answer"} <= first.keys()
    answer = first["answer"]
    assert {"text", "insufficientEvidence", "evidence"} <= answer.keys()
    assert isinstance(answer["text"], str)
    assert isinstance(answer["insufficientEvidence"], bool)
    assert isinstance(answer["evidence"], list)
    assert answer["evidence"]
    for item in answer["evidence"]:
        assert {"kind", "period"} <= item.keys()
    conversation_id = first["conversationId"]

    # 2. A follow-up in the same conversation.
    second = await ask(client, "5분 단위로 다시 보여 줘", conversation_id)
    assert second["conversationId"] == conversation_id

    # 3. The conversation list holds that one conversation.
    listed = (await call(client, "GET", CONVERSATIONS)).json()
    assert [item["id"] for item in listed] == [conversation_id]

    # 4. The conversation holds both questions in the order sent.
    conversation = (
        await call(client, "GET", f"{CONVERSATIONS}/{conversation_id}")
    ).json()
    assert [question["id"] for question in conversation["questions"]] == [
        first["id"],
        second["id"],
    ]

    # 5. Delete it; it is gone.
    deleted = await call(
        client, "DELETE", f"{CONVERSATIONS}/{conversation_id}", status=204
    )
    assert deleted.content == b""
    missing = await call(
        client, "GET", f"{CONVERSATIONS}/{conversation_id}", status=404
    )
    assert missing.json()["error"]["status"] == "AGENT_CONVERSATION_NOT_FOUND"


@pytest.mark.asyncio
async def test_a_streamed_question_is_accepted_then_done_and_kept(
    client: httpx2.AsyncClient,
) -> None:
    """TC-18: the events of a streamed question over real HTTP."""
    question_id = str(uuid4())
    async with client.stream(
        "POST",
        STREAM,
        json={"id": question_id, "conversationId": None, "text": "오늘 집중은?"},
    ) as response:
        assert response.status_code == 200
        assert response.headers["Content-Type"].startswith("text/event-stream")
        lines = [line async for line in response.aiter_lines()]

    events = stream_events(lines)
    assert events[0].name == "accepted"
    assert events[0].data["id"] == question_id
    assert events[-1].name == "done"
    done = events[-1].data
    assert done["id"] == question_id
    assert done["conversationId"] == events[0].data["conversationId"]

    conversation = (
        await call(client, "GET", f"{CONVERSATIONS}/{done['conversationId']}")
    ).json()
    assert conversation["questions"] == [done]

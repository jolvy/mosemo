"""Every route that needs the login session store answers 503 while Redis
cannot be reached; the Kakao login start does not use it (#537 AC-6)."""

import hashlib
from collections.abc import AsyncIterator
from unittest.mock import create_autospec
from uuid import UUID, uuid4

import httpx2
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.entrypoints.api.contexts import LABELS
from mosemo.entrypoints.api.exception_handlers import register_exception_handlers
from mosemo.identity.bootstrap import Identity, IdentityConfig
from mosemo.identity.domain.login_sessions import (
    RefreshToken,
    SessionStoreUnavailableError,
)
from mosemo.identity.domain.pkce import create_code_challenge
from mosemo.identity.infrastructure.kakao_client import KakaoClient
from mosemo.identity.infrastructure.tables import accounts
from mosemo.platform.clock import utc_now
from mosemo.platform.providers import get_session
from mosemo.platform.redis.client import create_redis_client
from mosemo.shared.presentation.current_account import get_current_account
from tests.support.identity import (
    login_session_store,
    sign_up_dispatcher,
    token_service,
)

pytestmark = pytest.mark.asyncio

CODE_CHALLENGE = create_code_challenge("A" * 43)
# Nothing listens on port 1, so every command fails to connect at once.
UNREACHABLE_REDIS_URL = "redis://127.0.0.1:1/0"


@pytest_asyncio.fixture
async def factory(
    integration_database_url: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(integration_database_url)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def client(
    factory: async_sessionmaker[AsyncSession], identity_config: IdentityConfig
) -> AsyncIterator[httpx2.AsyncClient]:
    redis_client = create_redis_client(UNREACHABLE_REDIS_URL)
    identity = Identity(
        dispatcher=sign_up_dispatcher(),
        clock=utc_now,
        config=identity_config,
        redis_client=redis_client,
    )
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(identity.auth_router(), prefix="/api/v1/auth")
    app.include_router(identity.accounts_router(), prefix="/api/v1")
    # A route of another bounded context behind the same provider.
    app.include_router(LABELS.router(), prefix="/api/v1")
    app.dependency_overrides[get_current_account] = identity.current_account_provider()
    oauth_client = create_autospec(KakaoClient, instance=True)
    oauth_client.get_user_id.return_value = f"unavailable-{uuid4()}"
    oauth_client.create_authorization_url.return_value = (
        "https://kauth.kakao.com/oauth/authorize"
    )
    app.dependency_overrides[identity.get_login_client] = lambda: oauth_client
    app.dependency_overrides[identity.get_oauth_clients] = lambda: (
        lambda _provider: oauth_client
    )

    async def session() -> AsyncIterator[AsyncSession]:
        async with factory() as db_session:
            yield db_session

    app.dependency_overrides[get_session] = session
    try:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
        ) as http:
            yield http
    finally:
        await redis_client.aclose()
        async with factory() as db_session:
            await db_session.execute(
                delete(accounts).where(
                    accounts.c.provider_subject == oauth_client.get_user_id.return_value
                )
            )
            await db_session.commit()


def assert_session_unavailable(response: httpx2.Response) -> None:
    assert response.status_code == 503, response.text
    assert response.json()["error"]["status"] == "AUTH_SESSION_UNAVAILABLE"
    assert response.headers["retry-after"] == "1"


def bearer(identity_config: IdentityConfig, account_id: UUID) -> dict[str, str]:
    token = token_service(identity_config).issue_access_token(
        account_id, session_id=hashlib.sha256(b"family").hexdigest(), now=utc_now()
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/accounts/me"),
        ("DELETE", "/api/v1/accounts/me"),
        ("GET", "/api/v1/labels"),
        ("POST", "/api/v1/auth/logout"),
    ],
)
async def test_authenticated_routes_answer_503(
    client: httpx2.AsyncClient,
    identity_config: IdentityConfig,
    method: str,
    path: str,
) -> None:
    response = await client.request(
        method, path, headers=bearer(identity_config, uuid4())
    )

    assert_session_unavailable(response)


async def test_an_invalid_access_token_is_still_401(
    client: httpx2.AsyncClient,
) -> None:
    response = await client.get(
        "/api/v1/labels", headers={"Authorization": "Bearer not-a-token"}
    )

    assert response.status_code == 401


async def test_token_exchange_and_refresh_answer_503(
    client: httpx2.AsyncClient,
) -> None:
    exchange = await client.post(
        "/api/v1/auth/token",
        json={
            "grantType": "authorization_code",
            "code": "one-time-code",
            "codeVerifier": "A" * 43,
        },
    )
    refreshed = await client.post(
        "/api/v1/auth/refresh", json={"refreshToken": RefreshToken.issue().value}
    )

    assert_session_unavailable(exchange)
    assert_session_unavailable(refreshed)


async def test_login_starts_but_the_callback_answers_503_json(
    client: httpx2.AsyncClient,
) -> None:
    login = await client.get(
        "/api/v1/auth/kakao/login",
        params={"code_challenge": CODE_CHALLENGE, "code_challenge_method": "S256"},
        follow_redirects=False,
    )

    assert login.status_code == 302

    callback = await client.get(
        "/api/v1/auth/kakao/callback",
        params={
            "code": "kakao-code",
            "state": client.cookies.get("kakao_oauth_state"),
        },
        follow_redirects=False,
    )

    assert_session_unavailable(callback)
    assert "location" not in callback.headers
    assert callback.headers["cache-control"] == "no-store"
    assert len(callback.headers.get_list("set-cookie")) == 2


async def test_a_write_refused_for_full_memory_is_unavailable(
    identity_config: IdentityConfig, integration_redis_url: str
) -> None:
    """A write refused when memory is full is a Redis error like any other."""
    redis_client = create_redis_client(integration_redis_url)
    try:
        await redis_client.flushdb()
        await redis_client.config_set("maxmemory", "1")
        with pytest.raises(SessionStoreUnavailableError):
            await login_session_store(redis_client, identity_config).create(
                "session-id", account_id=uuid4(), refresh_digest="digest"
            )
    finally:
        await redis_client.config_set("maxmemory", "0")
        await redis_client.aclose()

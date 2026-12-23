"""Login sessions through the identity API on PostgreSQL and Redis (#537 AC-1~5)."""

import asyncio
import hashlib
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import UUID, uuid4

import httpx2
import jwt
import pytest
import pytest_asyncio
from fastapi import FastAPI
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.entrypoints.api.exception_handlers import register_exception_handlers
from mosemo.identity.bootstrap import Identity, IdentityConfig
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.authorization_codes import NativeAuthCode
from mosemo.identity.domain.pkce import create_code_challenge
from mosemo.identity.infrastructure.authorization_codes import AuthorizationCodeStore
from mosemo.platform.clock import utc_now
from mosemo.platform.providers import get_session
from mosemo.shared.presentation.current_account import get_current_account
from tests.support.identity import (
    delete_accounts,
    sign_in_session,
    sign_up_dispatcher,
    token_service,
)

pytestmark = pytest.mark.asyncio

CODE_VERIFIER = "A" * 43
REFRESH_TTL_MS = 2_592_000 * 1000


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
async def account_id(factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[UUID]:
    async with factory() as session:
        account = Account(provider=AccountProvider.KAKAO, provider_subject=str(uuid4()))
        session.add(account)
        await session.commit()
    try:
        yield account.id
    finally:
        async with factory() as session:
            await session.execute(delete_accounts(account.id))
            await session.commit()


def identity_app(
    identity: Identity, factory: async_sessionmaker[AsyncSession]
) -> FastAPI:
    """The identity routes as the API assembles them, over the test database."""
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(identity.auth_router(), prefix="/api/v1/auth")
    app.include_router(identity.accounts_router(), prefix="/api/v1")
    app.dependency_overrides[get_current_account] = identity.current_account_provider()

    async def session() -> AsyncIterator[AsyncSession]:
        async with factory() as db_session:
            yield db_session

    app.dependency_overrides[get_session] = session
    return app


@pytest_asyncio.fixture
async def client(
    factory: async_sessionmaker[AsyncSession],
    identity_config: IdentityConfig,
    integration_redis: Redis,
) -> AsyncIterator[httpx2.AsyncClient]:
    identity = Identity(
        dispatcher=sign_up_dispatcher(),
        clock=utc_now,
        config=identity_config,
        redis_client=integration_redis,
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=identity_app(identity, factory)),
        base_url="http://testserver",
    ) as http:
        yield http


async def sign_in(
    client: httpx2.AsyncClient,
    redis_client: Redis,
    identity_config: IdentityConfig,
    account_id: UUID,
) -> dict[str, str]:
    """Store a one-time code as the callback does and exchange it."""
    code, authorization_code = NativeAuthCode.issue(
        account_id=account_id, code_challenge=create_code_challenge(CODE_VERIFIER)
    )
    await AuthorizationCodeStore(redis_client, ttl=timedelta(seconds=60)).save(code)
    response = await client.post(
        "/api/v1/auth/token",
        json={
            "grantType": "authorization_code",
            "code": authorization_code,
            "codeVerifier": CODE_VERIFIER,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def refresh(client: httpx2.AsyncClient, refresh_token: str) -> httpx2.Response:
    return await client.post(
        "/api/v1/auth/refresh", json={"refreshToken": refresh_token}
    )


async def get_me(client: httpx2.AsyncClient, access_token: str) -> httpx2.Response:
    return await client.get(
        "/api/v1/accounts/me", headers={"Authorization": f"Bearer {access_token}"}
    )


async def logout(client: httpx2.AsyncClient, access_token: str) -> httpx2.Response:
    return await client.post(
        "/api/v1/auth/logout", headers={"Authorization": f"Bearer {access_token}"}
    )


def assert_invalid_refresh(response: httpx2.Response) -> None:
    assert response.status_code == 401
    assert response.json()["error"]["status"] == "AUTH_INVALID_REFRESH_TOKEN"


def assert_invalid_access(response: httpx2.Response) -> None:
    assert response.status_code == 401
    assert response.json()["error"]["status"] == "AUTH_INVALID_ACCESS_TOKEN"


def session_id_of(access_token: str) -> str:
    return jwt.decode(access_token, options={"verify_signature": False})["sid"]


async def all_keys(redis_client: Redis) -> list[str]:
    keys = await redis_client.keys("*")
    return sorted(key.decode() if isinstance(key, bytes) else key for key in keys)


async def test_exchange_issues_a_15_minute_token_and_stores_only_digests(
    client: httpx2.AsyncClient,
    integration_redis: Redis,
    identity_config: IdentityConfig,
    account_id: UUID,
) -> None:
    """AC-1."""
    tokens = await sign_in(client, integration_redis, identity_config, account_id)

    payload = jwt.decode(tokens["accessToken"], options={"verify_signature": False})
    assert payload["exp"] - payload["iat"] == 900
    assert tokens["expiresIn"] == 900
    assert tokens["tokenType"] == "Bearer"
    session_id = payload["sid"]
    family = tokens["refreshToken"].split(".")[0]
    assert session_id == hashlib.sha256(family.encode()).hexdigest()
    assert await all_keys(integration_redis) == [
        f"mosemo:account-login-sessions:{account_id}",
        f"mosemo:login-session:{session_id}",
    ]
    for key in await all_keys(integration_redis):
        assert 0 < await integration_redis.pttl(key) <= REFRESH_TTL_MS
        dumped = await integration_redis.dump(key)
        assert tokens["refreshToken"].encode() not in dumped
        assert family.encode() not in dumped
    assert (await get_me(client, tokens["accessToken"])).status_code == 200


async def test_refresh_rotates_the_pair_and_extends_the_session(
    client: httpx2.AsyncClient,
    integration_redis: Redis,
    identity_config: IdentityConfig,
    account_id: UUID,
) -> None:
    """AC-2."""
    tokens = await sign_in(client, integration_redis, identity_config, account_id)
    session_key = f"mosemo:login-session:{session_id_of(tokens['accessToken'])}"
    index_key = f"mosemo:account-login-sessions:{account_id}"
    await integration_redis.pexpire(session_key, 1000 * 60)
    await integration_redis.pexpire(index_key, 1000 * 60)

    refreshed = await refresh(client, tokens["refreshToken"])

    assert refreshed.status_code == 200
    assert refreshed.headers["cache-control"] == "no-store"
    pair = refreshed.json()
    assert pair["refreshToken"] != tokens["refreshToken"]
    assert pair["accessToken"] != tokens["accessToken"]
    assert session_id_of(pair["accessToken"]) == session_id_of(tokens["accessToken"])
    assert await integration_redis.pttl(session_key) > REFRESH_TTL_MS - 60_000
    assert await integration_redis.pttl(index_key) > REFRESH_TTL_MS - 60_000
    assert (await get_me(client, pair["accessToken"])).status_code == 200

    again = await refresh(client, pair["refreshToken"])

    assert again.status_code == 200


@pytest.mark.parametrize(
    "refresh_token", ["", "not-a-token", f"{'a' * 43}.{'b' * 43}", "a" * 200]
)
async def test_refresh_rejects_an_unknown_or_malformed_token(
    client: httpx2.AsyncClient, refresh_token: str
) -> None:
    """AC-2."""
    assert_invalid_refresh(await refresh(client, refresh_token))


async def test_a_replaced_refresh_token_ends_the_session(
    client: httpx2.AsyncClient,
    integration_redis: Redis,
    identity_config: IdentityConfig,
    account_id: UUID,
) -> None:
    """AC-3: reuse deletes the session, so its newer tokens fail too."""
    tokens = await sign_in(client, integration_redis, identity_config, account_id)
    pair = (await refresh(client, tokens["refreshToken"])).json()

    assert_invalid_refresh(await refresh(client, tokens["refreshToken"]))

    assert_invalid_refresh(await refresh(client, pair["refreshToken"]))
    assert_invalid_access(await get_me(client, pair["accessToken"]))


async def test_concurrent_refreshes_of_one_token_leave_no_session(
    client: httpx2.AsyncClient,
    integration_redis: Redis,
    identity_config: IdentityConfig,
    account_id: UUID,
) -> None:
    """AC-3: one 200 and one 401, then the session is gone."""
    tokens = await sign_in(client, integration_redis, identity_config, account_id)

    responses = await asyncio.gather(
        refresh(client, tokens["refreshToken"]),
        refresh(client, tokens["refreshToken"]),
    )

    assert sorted(response.status_code for response in responses) == [200, 401]
    session_key = f"mosemo:login-session:{session_id_of(tokens['accessToken'])}"
    assert await integration_redis.exists(session_key) == 0
    (winner,) = [response for response in responses if response.status_code == 200]
    assert_invalid_refresh(await refresh(client, winner.json()["refreshToken"]))


async def test_a_token_forged_from_the_access_token_session_id_deletes_nothing(
    client: httpx2.AsyncClient,
    integration_redis: Redis,
    identity_config: IdentityConfig,
    account_id: UUID,
) -> None:
    """AC-3: the access token carries no family, so its holder cannot end the
    session as a reuse."""
    tokens = await sign_in(client, integration_redis, identity_config, account_id)
    session_id = session_id_of(tokens["accessToken"])
    secret = tokens["refreshToken"].split(".")[1]

    for forged in (
        session_id,
        f"{session_id}.{secret}",
        f"{session_id[:43]}.{secret}",
    ):
        assert_invalid_refresh(await refresh(client, forged))

    assert (await refresh(client, tokens["refreshToken"])).status_code == 200


async def test_logout_ends_only_its_login_session(
    client: httpx2.AsyncClient,
    integration_redis: Redis,
    identity_config: IdentityConfig,
    account_id: UUID,
) -> None:
    """AC-4."""
    first = await sign_in(client, integration_redis, identity_config, account_id)
    second = await sign_in(client, integration_redis, identity_config, account_id)

    response = await logout(client, first["accessToken"])

    assert response.status_code == 204
    assert response.content == b""
    assert_invalid_access(await get_me(client, first["accessToken"]))
    assert_invalid_refresh(await refresh(client, first["refreshToken"]))
    assert_invalid_access(await logout(client, first["accessToken"]))
    assert (await get_me(client, second["accessToken"])).status_code == 200
    assert (await refresh(client, second["refreshToken"])).status_code == 200


async def test_tokens_without_a_session_or_a_session_id_are_rejected(
    client: httpx2.AsyncClient, identity_config: IdentityConfig, account_id: UUID
) -> None:
    """AC-4: a token of no session, and one issued before login sessions."""
    service = token_service(identity_config)
    without_session = service.issue_access_token(
        account_id, session_id="0" * 64, now=utc_now()
    )
    payload = jwt.decode(without_session, options={"verify_signature": False})
    del payload["sid"]
    without_sid = jwt.encode(payload, identity_config.jwt_secret_key, "HS256")

    for token in (without_session, without_sid):
        assert_invalid_access(await get_me(client, token))
        assert_invalid_access(await logout(client, token))


async def test_a_session_of_another_account_does_not_authenticate(
    client: httpx2.AsyncClient,
    integration_redis: Redis,
    identity_config: IdentityConfig,
    account_id: UUID,
) -> None:
    tokens = await sign_in(client, integration_redis, identity_config, account_id)
    forged = token_service(identity_config).issue_access_token(
        uuid4(), session_id=session_id_of(tokens["accessToken"]), now=utc_now()
    )

    assert_invalid_access(await get_me(client, forged))


async def test_account_deletion_deletes_every_login_session(
    client: httpx2.AsyncClient,
    integration_redis: Redis,
    identity_config: IdentityConfig,
    account_id: UUID,
) -> None:
    """AC-5."""
    first = await sign_in(client, integration_redis, identity_config, account_id)
    second = await sign_in(client, integration_redis, identity_config, account_id)
    other_account = uuid4()
    await sign_in_session(integration_redis, identity_config, other_account, utc_now())
    others = await all_keys(integration_redis)

    response = await client.delete(
        "/api/v1/accounts/me",
        headers={"Authorization": f"Bearer {first['accessToken']}"},
    )

    assert response.status_code == 204
    remaining = await all_keys(integration_redis)
    assert not [key for key in remaining if key.endswith(str(account_id))]
    for tokens in (first, second):
        session_key = f"mosemo:login-session:{session_id_of(tokens['accessToken'])}"
        assert session_key not in remaining
        assert_invalid_refresh(await refresh(client, tokens["refreshToken"]))
    assert len(remaining) == len(others) - 3


async def test_account_deletion_settles_even_when_redis_fails_and_refresh_is_refused(
    factory: async_sessionmaker[AsyncSession],
    client: httpx2.AsyncClient,
    integration_redis: Redis,
    identity_config: IdentityConfig,
    account_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-5: a Redis failure at the session deletion still answers 204, and the
    remaining session's refresh is refused by the account check."""
    tokens = await sign_in(client, integration_redis, identity_config, account_id)

    async def unavailable(*_args: object, **_kwargs: object) -> object:
        raise RedisConnectionError

    monkeypatch.setattr(integration_redis, "smembers", unavailable)
    response = await client.delete(
        "/api/v1/accounts/me",
        headers={"Authorization": f"Bearer {tokens['accessToken']}"},
    )
    monkeypatch.undo()

    assert response.status_code == 204
    session_key = f"mosemo:login-session:{session_id_of(tokens['accessToken'])}"
    assert await integration_redis.exists(session_key) == 1
    assert_invalid_refresh(await refresh(client, tokens["refreshToken"]))
    assert await integration_redis.exists(session_key) == 0

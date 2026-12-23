from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import create_autospec
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx2
import pytest
import pytest_asyncio
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.entrypoints.api.contexts import LABELS
from mosemo.entrypoints.api.exception_handlers import register_exception_handlers
from mosemo.identity.bootstrap import Identity, IdentityConfig
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.pkce import create_code_challenge
from mosemo.identity.infrastructure.kakao_client import KakaoClient
from mosemo.labels.domain.labels import Label, default_labels
from mosemo.labels.infrastructure.labels import LabelRepository
from mosemo.platform.clock import utc_now
from mosemo.platform.database.engine import get_session
from mosemo.shared.presentation.current_account import get_current_account
from tests.support.identity import sign_in_session, sign_up_dispatcher


@pytest_asyncio.fixture
async def label_catalog_client(
    integration_database_url: str,
    integration_redis: Redis,
    identity_config: IdentityConfig,
) -> AsyncIterator[tuple[httpx2.AsyncClient, async_sessionmaker[AsyncSession]]]:
    engine = create_async_engine(integration_database_url)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            session_factory = async_sessionmaker(
                connection,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )

            # The API's identity routes over the test Redis; the labels
            # handlers make the default labels on the first sign-in.
            identity = Identity(
                dispatcher=sign_up_dispatcher(),
                clock=utc_now,
                config=identity_config,
                redis_client=integration_redis,
            )
            app = FastAPI()
            register_exception_handlers(app)
            app.include_router(identity.auth_router(), prefix="/api/v1/auth")
            app.include_router(LABELS.router(), prefix="/api/v1")
            app.dependency_overrides[get_current_account] = (
                identity.current_account_provider()
            )

            async def override_session() -> AsyncIterator[AsyncSession]:
                async with session_factory() as session:
                    yield session

            app.dependency_overrides[get_session] = override_session
            oauth_client = create_autospec(KakaoClient, instance=True)
            oauth_client.get_user_id.return_value = f"catalog-login-{uuid4()}"
            oauth_client.create_authorization_url.return_value = (
                "https://kauth.kakao.com/oauth/authorize"
            )
            app.dependency_overrides[identity.get_login_client] = lambda: oauth_client
            app.dependency_overrides[identity.get_oauth_clients] = lambda: (
                lambda provider: oauth_client
            )
            try:
                async with httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as client:
                    yield client, session_factory
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_http_login_prepares_defaults_once_and_preserves_catalog(
    label_catalog_client: tuple[httpx2.AsyncClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, _ = label_catalog_client
    verifier = "A" * 43
    catalogs = []
    for _ in range(2):
        login = await client.get(
            "/api/v1/auth/kakao/login",
            params={
                "code_challenge": create_code_challenge(verifier),
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert login.status_code == 302
        callback = await client.get(
            "/api/v1/auth/kakao/callback",
            params={
                "code": "provider-code",
                "state": client.cookies.get("kakao_oauth_state"),
            },
            follow_redirects=False,
        )
        assert callback.status_code == 302
        code = parse_qs(urlsplit(callback.headers["location"]).query)["code"][0]
        token = await client.post(
            "/api/v1/auth/token",
            json={
                "grantType": "authorization_code",
                "code": code,
                "codeVerifier": verifier,
            },
        )
        assert token.status_code == 200
        catalog = await client.get(
            "/api/v1/labels",
            headers={"Authorization": f"Bearer {token.json()['accessToken']}"},
        )
        assert catalog.status_code == 200
        catalogs.append(catalog.json())

    assert [label["displayName"] for label in catalogs[0]] == [
        "소통",
        "쇼핑",
        "여가",
        "코딩",
        "학습",
    ]
    assert all(label["archivedAt"] is None for label in catalogs[0])
    assert catalogs[1] == catalogs[0]


@pytest.mark.asyncio
async def test_label_catalog_returns_owned_active_and_archived_labels(
    label_catalog_client: tuple[httpx2.AsyncClient, async_sessionmaker[AsyncSession]],
    integration_redis: Redis,
    identity_config: IdentityConfig,
) -> None:
    client, session_factory = label_catalog_client
    created_at = datetime(2026, 9, 25, 1, 2, 3, tzinfo=UTC)
    updated_at = datetime(2026, 9, 26, 4, 5, 6, tzinfo=UTC)
    archived_at = datetime(2026, 9, 27, 7, 8, 9, tzinfo=UTC)
    async with session_factory() as session:
        owner = Account(
            provider=AccountProvider.KAKAO,
            provider_subject=f"label-catalog-{uuid4()}",
        )
        session.add(owner)
        other = Account(
            provider=AccountProvider.KAKAO,
            provider_subject=f"label-catalog-{uuid4()}",
        )
        session.add(other)
        await session.flush()
        defaults = default_labels(owner.id)
        LabelRepository().add_all(session, defaults)
        defaults[0].created_at = created_at
        defaults[0].updated_at = updated_at
        defaults[0].archived_at = archived_at
        custom_active = Label(account_id=owner.id, display_name="독서")
        custom_archived = Label(
            account_id=owner.id,
            display_name="산책",
            archived_at=archived_at,
        )
        custom_archived.created_at = created_at
        custom_archived.updated_at = updated_at
        session.add_all(
            [
                custom_active,
                custom_archived,
                Label(account_id=other.id, display_name="다른 계정의 라벨"),
            ]
        )
        await session.flush()
        owner_id = owner.id
        expected_ids = {
            label.display_name: str(label.id)
            for label in [*defaults, custom_active, custom_archived]
        }
        await session.commit()

    token, _ = await sign_in_session(
        integration_redis, identity_config, owner_id, utc_now()
    )
    response = await client.get(
        "/api/v1/labels",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200
    labels = response.json()
    assert isinstance(labels, list)
    assert len(labels) == 7
    assert [label["displayName"] for label in labels] == sorted(expected_ids)
    by_name = {label["displayName"]: label for label in labels}
    assert set(by_name) == set(expected_ids)
    for name, label in by_name.items():
        assert set(label) == {
            "id",
            "displayName",
            "createdAt",
            "updatedAt",
            "archivedAt",
        }
        assert label["id"] == expected_ids[name]
    assert by_name["코딩"] == {
        "id": expected_ids["코딩"],
        "displayName": "코딩",
        "createdAt": "2026-09-25T01:02:03Z",
        "updatedAt": "2026-09-26T04:05:06Z",
        "archivedAt": "2026-09-27T07:08:09Z",
    }
    assert by_name["산책"]["archivedAt"] == "2026-09-27T07:08:09Z"
    assert by_name["독서"]["archivedAt"] is None
    assert by_name["학습"]["archivedAt"] is None


@pytest.mark.asyncio
async def test_label_catalog_returns_empty_array_for_account_without_labels(
    label_catalog_client: tuple[httpx2.AsyncClient, async_sessionmaker[AsyncSession]],
    integration_redis: Redis,
    identity_config: IdentityConfig,
) -> None:
    client, session_factory = label_catalog_client
    async with session_factory() as session:
        account = Account(
            provider=AccountProvider.KAKAO,
            provider_subject=f"label-catalog-empty-{uuid4()}",
        )
        session.add(account)
        await session.flush()
        account_id = account.id
        await session.commit()

    token, _ = await sign_in_session(
        integration_redis, identity_config, account_id, utc_now()
    )
    response = await client.get(
        "/api/v1/labels",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_label_catalog_rejects_missing_and_invalid_tokens(
    label_catalog_client: tuple[httpx2.AsyncClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, _ = label_catalog_client
    responses = [
        await client.get("/api/v1/labels"),
        await client.get(
            "/api/v1/labels",
            headers={"Authorization": "Bearer invalid-token"},
        ),
    ]

    for response in responses:
        assert response.status_code == 401
        assert response.json() == {
            "error": {
                "status": "AUTH_INVALID_ACCESS_TOKEN",
                "code": 401,
                "message": "Invalid or expired access token",
                "details": [],
            }
        }
        assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_label_catalog_rejects_token_for_deleted_account(
    label_catalog_client: tuple[httpx2.AsyncClient, async_sessionmaker[AsyncSession]],
    integration_redis: Redis,
    identity_config: IdentityConfig,
) -> None:
    client, session_factory = label_catalog_client
    async with session_factory() as session:
        account = Account(
            provider=AccountProvider.KAKAO,
            provider_subject=f"label-catalog-deleted-{uuid4()}",
        )
        session.add(account)
        await session.flush()
        token, _ = await sign_in_session(
            integration_redis, identity_config, account.id, utc_now()
        )
        await session.delete(account)
        await session.commit()

    response = await client.get(
        "/api/v1/labels",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 401
    assert response.json()["error"] == {
        "status": "AUTH_INVALID_ACCESS_TOKEN",
        "code": 401,
        "message": "Invalid or expired access token",
        "details": [],
    }
    assert response.headers["www-authenticate"] == "Bearer"

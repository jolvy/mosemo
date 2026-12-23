"""`POST /api/v1/auth/token` refuses a deleted account's code (#397 TC-2)."""

import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from unittest.mock import create_autospec
from uuid import uuid4

import httpx2
import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.identity.application.sign_in import ExchangeAuthorizationCode
from mosemo.identity.application.tokens import Logout, RefreshSession
from mosemo.identity.bootstrap import IdentityConfig
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.authorization_codes import NativeAuthCode
from mosemo.identity.domain.pkce import create_code_challenge
from mosemo.identity.infrastructure.authorization_codes import (
    KEY_PREFIX,
    AuthorizationCodeStore,
)
from mosemo.identity.infrastructure.queries import AccountQuery
from mosemo.identity.presentation.auth.router import create_token_router
from mosemo.platform.clock import utc_now
from mosemo.platform.providers import get_session
from tests.support.identity import delete_accounts, login_session_store, token_service
from tests.support.identity_app import make_identity_app

CODE_VERIFIER = "A" * 43


@pytest.mark.asyncio
async def test_token_exchange_rejects_deleted_account_and_keeps_the_code(
    integration_database_url: str,
    integration_redis: Redis,
    identity_config: IdentityConfig,
) -> None:
    engine = create_async_engine(integration_database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    auth_codes = AuthorizationCodeStore(integration_redis, ttl=timedelta(minutes=1))
    account = Account(provider=AccountProvider.KAKAO, provider_subject=str(uuid4()))
    try:
        async with factory() as session:
            session.add(account)
            await session.flush()
            account.request_deletion(datetime(2026, 12, 2, tzinfo=UTC))
            await session.commit()
        code, authorization_code = NativeAuthCode.issue(
            account_id=account.id, code_challenge=create_code_challenge(CODE_VERIFIER)
        )
        await auth_codes.save(code)

        app = make_identity_app(
            create_token_router(
                exchange_authorization_code=ExchangeAuthorizationCode(
                    accounts=AccountQuery(),
                    auth_codes=auth_codes,
                    sessions=login_session_store(integration_redis, identity_config),
                    token_service=token_service(identity_config),
                    clock=utc_now,
                ),
                refresh_session=create_autospec(RefreshSession, instance=True),
                logout=create_autospec(Logout, instance=True),
                access_token_ttl_seconds=identity_config.access_token_ttl_seconds,
            ),
            identity_config=identity_config,
            prefix="/auth",
        )

        async def session_override() -> AsyncIterator[AsyncSession]:
            async with factory() as db_session:
                yield db_session

        app.dependency_overrides[get_session] = session_override
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.post(
                "/api/v1/auth/token",
                json={
                    "grantType": "authorization_code",
                    "code": authorization_code,
                    "codeVerifier": CODE_VERIFIER,
                },
            )

        assert response.status_code == 403
        assert response.json() == {
            "error": {
                "status": "AUTH_ACCOUNT_DELETION_PENDING",
                "code": 403,
                "message": "Account deletion is in progress",
                "details": [],
            }
        }
        assert "accessToken" not in response.text
        digest = hashlib.sha256(authorization_code.encode()).hexdigest()
        assert await integration_redis.exists(KEY_PREFIX + digest) == 1
        assert await integration_redis.keys("mosemo:login-session:*") == []
    finally:
        async with factory() as session:
            await session.execute(delete_accounts(account.id))
            await session.commit()
        await engine.dispose()

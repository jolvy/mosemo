"""`DELETE /api/v1/accounts/me` on PostgreSQL: the deletion mark and the lock."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import create_autospec
from uuid import UUID, uuid4

import httpx2
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.identity.application.accounts import GetAccount, RequestAccountDeletion
from mosemo.identity.bootstrap import IdentityConfig
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.infrastructure.accounts import AccountRepository
from mosemo.identity.infrastructure.login_sessions import LoginSessionStore
from mosemo.identity.infrastructure.tables import accounts
from mosemo.identity.presentation.accounts.router import create_router
from mosemo.platform.clock import utc_now
from mosemo.platform.database.persistence import account_lock_key
from mosemo.platform.providers import get_session
from mosemo.shared.application.events import EventDispatcher
from tests.support.clock import FakeClock
from tests.support.identity import delete_accounts, issue_access_token
from tests.support.identity_app import make_identity_app

pytestmark = pytest.mark.asyncio

DELETED_AT = datetime(2026, 12, 2, 9, 30, 15, 123456, tzinfo=UTC)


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


@pytest_asyncio.fixture
async def client(
    factory: async_sessionmaker[AsyncSession], identity_config: IdentityConfig
) -> AsyncIterator[httpx2.AsyncClient]:
    repository = AccountRepository()
    app: FastAPI = make_identity_app(
        create_router(
            get_account=GetAccount(accounts=repository),
            request_account_deletion=RequestAccountDeletion(
                accounts=repository,
                # The login sessions are checked in test_login_sessions_api.py.
                sessions=create_autospec(LoginSessionStore, instance=True),
                dispatcher=EventDispatcher(),
                clock=FakeClock(DELETED_AT),
            ),
        ),
        identity_config=identity_config,
    )

    async def session() -> AsyncIterator[AsyncSession]:
        async with factory() as db_session:
            yield db_session

    app.dependency_overrides[get_session] = session
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        yield http


def bearer(identity_config: IdentityConfig, account_id: UUID) -> dict[str, str]:
    token = issue_access_token(identity_config, account_id, utc_now())
    return {"Authorization": f"Bearer {token}"}


async def stored_deleted_at(
    factory: async_sessionmaker[AsyncSession], account_id: UUID
) -> datetime | None:
    async with factory() as session:
        return await session.scalar(
            select(accounts.c.deleted_at).where(accounts.c.id == account_id)
        )


async def test_delete_marks_the_account_once(
    client: httpx2.AsyncClient,
    factory: async_sessionmaker[AsyncSession],
    identity_config: IdentityConfig,
    account_id: UUID,
) -> None:
    headers = bearer(identity_config, account_id)

    first = await client.delete("/api/v1/accounts/me", headers=headers)

    assert first.status_code == 204
    assert first.content == b""
    assert await stored_deleted_at(factory, account_id) == DELETED_AT

    second = await client.delete("/api/v1/accounts/me", headers=headers)

    assert second.status_code == 401
    assert second.json()["error"]["status"] == "AUTH_INVALID_ACCESS_TOKEN"
    assert await stored_deleted_at(factory, account_id) == DELETED_AT


async def test_delete_of_an_unknown_account_is_unauthorized(
    client: httpx2.AsyncClient, identity_config: IdentityConfig
) -> None:
    response = await client.delete(
        "/api/v1/accounts/me", headers=bearer(identity_config, uuid4())
    )

    assert response.status_code == 401
    assert response.json()["error"]["status"] == "AUTH_INVALID_ACCESS_TOKEN"


async def test_delete_under_a_held_account_lock_is_busy_then_succeeds(
    client: httpx2.AsyncClient,
    factory: async_sessionmaker[AsyncSession],
    identity_config: IdentityConfig,
    account_id: UUID,
) -> None:
    headers = bearer(identity_config, account_id)
    async with factory() as holder, holder.begin():
        await holder.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": account_lock_key(account_id)},
        )
        busy = await client.delete("/api/v1/accounts/me", headers=headers)

    assert busy.status_code == 503
    assert busy.json() == {
        "error": {
            "status": "AUTH_ACCOUNT_BUSY",
            "code": 503,
            "message": "Account is busy",
            "details": [],
        }
    }
    assert busy.headers["Retry-After"] == "1"
    assert await stored_deleted_at(factory, account_id) is None

    released = await client.delete("/api/v1/accounts/me", headers=headers)

    assert released.status_code == 204
    assert await stored_deleted_at(factory, account_id) == DELETED_AT

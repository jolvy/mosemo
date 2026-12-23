"""Sign-in and one-time authorization codes in a real PostgreSQL and Redis (AC-7)."""

import asyncio
import contextlib
import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, create_autospec
from uuid import UUID

import pytest
import pytest_asyncio
from redis.asyncio import Redis
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.identity.application.sign_in import (
    ExchangeAuthorizationCode,
    InvalidAuthorizationCodeError,
    LogIn,
)
from mosemo.identity.application.tokens import TokenPair
from mosemo.identity.bootstrap import IdentityConfig
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.authorization_codes import NativeAuthCode
from mosemo.identity.domain.login_sessions import SessionStoreUnavailableError
from mosemo.identity.domain.pkce import create_code_challenge
from mosemo.identity.infrastructure.accounts import AccountRepository
from mosemo.identity.infrastructure.authorization_codes import (
    KEY_PREFIX,
    AuthorizationCodeStore,
)
from mosemo.identity.infrastructure.kakao_client import KakaoClient
from mosemo.identity.infrastructure.queries import AccountQuery
from mosemo.identity.infrastructure.tables import accounts as account_table
from mosemo.labels.domain.labels import Label, default_labels
from mosemo.labels.infrastructure.tables import labels as label_table
from mosemo.platform.clock import utc_now
from mosemo.shared.application.clock import Clock
from tests.support.clock import FakeClock
from tests.support.identity import (
    delete_accounts,
    login_session_store,
    sign_up_dispatcher,
    token_service,
)

CODE_VERIFIER = "A" * 43
CODE_CHALLENGE = create_code_challenge(CODE_VERIFIER)


def code_store(
    redis_client: Redis,
    identity_config: IdentityConfig,
    *,
    ttl: timedelta | None = None,
) -> AuthorizationCodeStore:
    return AuthorizationCodeStore(
        redis_client,
        ttl=ttl or timedelta(seconds=identity_config.authorization_code_ttl_seconds),
    )


class SignIn:
    """The sign-in use cases bound to one session, as the API calls them."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        oauth_client: Mock,
        auth_codes: AuthorizationCodeStore,
        redis_client: Redis,
        identity_config: IdentityConfig,
        clock: Clock,
    ) -> None:
        self._session = session
        self._oauth_client = oauth_client
        # The same temporary default label handler as the API (AccountCreated).
        dispatcher = sign_up_dispatcher()
        self._log_in = LogIn(
            accounts=AccountRepository(),
            auth_codes=auth_codes,
            dispatcher=dispatcher,
            clock=clock,
        )
        self._exchange = ExchangeAuthorizationCode(
            accounts=AccountQuery(),
            auth_codes=auth_codes,
            sessions=login_session_store(redis_client, identity_config),
            token_service=token_service(identity_config),
            clock=clock,
        )

    async def login(self, *, provider_subject: str) -> str:
        self._oauth_client.get_user_id.return_value = provider_subject
        return await self._log_in.execute(
            self._session,
            oauth_clients=lambda _provider: self._oauth_client,
            provider=AccountProvider.KAKAO,
            code="authorization-code",
            code_challenge=CODE_CHALLENGE,
        )

    async def exchange(
        self, authorization_code: str, *, code_verifier: str = CODE_VERIFIER
    ) -> TokenPair:
        return await self._exchange.execute(
            self._session,
            authorization_code=authorization_code,
            code_verifier=code_verifier,
        )


def make_sign_in(
    session: AsyncSession,
    redis_client: Redis,
    identity_config: IdentityConfig,
    *,
    auth_codes: AuthorizationCodeStore | None = None,
    clock: Clock | None = None,
) -> SignIn:
    return SignIn(
        session=session,
        oauth_client=create_autospec(KakaoClient, instance=True),
        auth_codes=auth_codes or code_store(redis_client, identity_config),
        redis_client=redis_client,
        identity_config=identity_config,
        clock=clock or FakeClock(utc_now()),
    )


async def find_account(session: AsyncSession, provider_subject: str) -> Account | None:
    return await session.scalar(
        select(Account).where(
            account_table.c.provider == AccountProvider.KAKAO,
            account_table.c.provider_subject == provider_subject,
        )
    )


async def add_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> UUID:
    async with session_factory() as session:
        account = Account(
            provider=AccountProvider.KAKAO,
            provider_subject=f"integration-{secrets.token_hex(8)}",
        )
        session.add(account)
        await session.commit()
        return account.id


async def save_code(
    redis_client: Redis, identity_config: IdentityConfig, account_id: UUID
) -> str:
    code, authorization_code = NativeAuthCode.issue(
        account_id=account_id, code_challenge=CODE_CHALLENGE
    )
    await code_store(redis_client, identity_config).save(code)
    return authorization_code


def code_key(authorization_code: str) -> str:
    return KEY_PREFIX + hashlib.sha256(authorization_code.encode()).hexdigest()


@pytest_asyncio.fixture
async def session_factory(integration_database_url: str):
    engine = create_async_engine(integration_database_url)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_login_stores_only_the_code_digest_with_the_code_ttl(
    integration_session: AsyncSession,
    integration_redis: Redis,
    identity_config: IdentityConfig,
) -> None:
    provider_subject = f"integration-{secrets.token_hex(8)}"
    sign_in = make_sign_in(integration_session, integration_redis, identity_config)

    authorization_code = await sign_in.login(provider_subject=provider_subject)

    account = await find_account(integration_session, provider_subject)
    assert account is not None
    keys = [
        key.decode() if isinstance(key, bytes) else key
        for key in await integration_redis.keys("*")
    ]
    assert keys == [code_key(authorization_code)]
    ttl = await integration_redis.pttl(keys[0])
    assert 0 < ttl <= identity_config.authorization_code_ttl_seconds * 1000
    stored = await integration_redis.get(keys[0])
    assert isinstance(stored, bytes)
    assert authorization_code.encode() not in stored
    assert str(account.id).encode() in stored


@pytest.mark.asyncio
async def test_login_keeps_the_committed_account_when_the_code_store_fails(
    integration_database_url: str,
    session_factory: async_sessionmaker[AsyncSession],
    integration_redis: Redis,
    identity_config: IdentityConfig,
) -> None:
    provider_subject = f"integration-{secrets.token_hex(8)}"
    failing = create_autospec(AuthorizationCodeStore, instance=True)
    failing.save.side_effect = SessionStoreUnavailableError
    try:
        async with session_factory() as session:
            with pytest.raises(SessionStoreUnavailableError):
                await make_sign_in(
                    session, integration_redis, identity_config, auth_codes=failing
                ).login(provider_subject=provider_subject)

        async with session_factory() as session:
            assert await find_account(session, provider_subject) is not None
    finally:
        async with session_factory() as session:
            await session.execute(
                delete(account_table).where(
                    account_table.c.provider_subject == provider_subject
                )
            )
            await session.commit()


@pytest.mark.asyncio
async def test_kakao_login_creates_defaults_once_and_keeps_label_ids(
    integration_session: AsyncSession,
    integration_redis: Redis,
    identity_config: IdentityConfig,
) -> None:
    provider_subject = f"integration-{secrets.token_hex(8)}"
    sign_in = make_sign_in(integration_session, integration_redis, identity_config)

    await sign_in.login(provider_subject=provider_subject)
    account = await find_account(integration_session, provider_subject)
    assert account is not None
    first_labels = (
        await integration_session.scalars(
            select(Label)
            .where(label_table.c.account_id == account.id)
            .order_by(label_table.c.display_name)
        )
    ).all()
    assert len(first_labels) == 5
    first_label_ids = [label.id for label in first_labels]
    assert sorted(label.display_name for label in first_labels) == sorted(
        ("코딩", "학습", "소통", "쇼핑", "여가")
    )
    await integration_session.commit()

    await sign_in.login(provider_subject=provider_subject)
    second_labels = (
        await integration_session.scalars(
            select(Label)
            .where(label_table.c.account_id == account.id)
            .order_by(label_table.c.display_name)
        )
    ).all()
    assert [label.id for label in second_labels] == first_label_ids


@pytest.mark.asyncio
async def test_authorization_code_is_consumed_once_concurrently(
    session_factory: async_sessionmaker[AsyncSession],
    integration_redis: Redis,
    identity_config: IdentityConfig,
) -> None:
    """AC-7: of two concurrent exchanges of one code, one gets tokens."""
    account_id = await add_account(session_factory)
    try:
        authorization_code = await save_code(
            integration_redis, identity_config, account_id
        )

        async def exchange() -> TokenPair | None:
            async with session_factory() as session:
                try:
                    return await make_sign_in(
                        session, integration_redis, identity_config
                    ).exchange(authorization_code)
                except InvalidAuthorizationCodeError:
                    return None

        results = await asyncio.gather(*(exchange() for _ in range(5)))

        pairs = [result for result in results if result is not None]
        assert len(pairs) == 1
        claims = token_service(identity_config).decode_access_token(
            pairs[0].access_token
        )
        assert claims.account_id == account_id
        assert await integration_redis.exists(code_key(authorization_code)) == 0
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_wrong_verifier_keeps_the_code_for_the_right_one(
    session_factory: async_sessionmaker[AsyncSession],
    integration_redis: Redis,
    identity_config: IdentityConfig,
) -> None:
    """AC-7: a verifier mismatch leaves the code."""
    account_id = await add_account(session_factory)
    try:
        authorization_code = await save_code(
            integration_redis, identity_config, account_id
        )
        async with session_factory() as session:
            sign_in = make_sign_in(session, integration_redis, identity_config)
            with pytest.raises(InvalidAuthorizationCodeError):
                await sign_in.exchange(authorization_code, code_verifier="B" * 43)
            assert await integration_redis.exists(code_key(authorization_code)) == 1

            pair = await sign_in.exchange(authorization_code)

        assert pair.refresh_token
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_expired_authorization_code_is_invalid(
    session_factory: async_sessionmaker[AsyncSession],
    integration_redis: Redis,
    identity_config: IdentityConfig,
) -> None:
    """AC-7: the code is gone when its TTL ends, so the exchange is a 400."""
    account_id = await add_account(session_factory)
    short = code_store(
        integration_redis, identity_config, ttl=timedelta(milliseconds=50)
    )
    try:
        code, authorization_code = NativeAuthCode.issue(
            account_id=account_id, code_challenge=CODE_CHALLENGE
        )
        await short.save(code)
        await asyncio.sleep(0.2)

        async with session_factory() as session:
            with pytest.raises(InvalidAuthorizationCodeError):
                await make_sign_in(
                    session, integration_redis, identity_config, auth_codes=short
                ).exchange(authorization_code)
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_login_commits", [True, False])
async def test_concurrent_first_login_uses_account_created_by_other_request(
    session_factory: async_sessionmaker[AsyncSession],
    integration_redis: Redis,
    identity_config: IdentityConfig,
    first_login_commits: bool,
) -> None:
    provider_subject = f"integration-{secrets.token_hex(8)}"
    login_time = datetime(2001, 2, 3, 4, 5, 6, tzinfo=UTC)
    winner = session_factory()
    login_task: asyncio.Task[str] | None = None

    async def login() -> str:
        async with session_factory() as session:
            return await make_sign_in(
                session,
                integration_redis,
                identity_config,
                clock=FakeClock(login_time),
            ).login(provider_subject=provider_subject)

    try:
        await winner.begin()
        winner_account = Account(
            provider=AccountProvider.KAKAO,
            provider_subject=provider_subject,
        )
        winner.add(winner_account)
        await winner.flush()
        winner_labels = default_labels(winner_account.id)
        winner.add_all(winner_labels)
        await winner.flush()
        winner_xid = await winner.scalar(text("SELECT pg_current_xact_id()::text"))

        login_task = asyncio.create_task(login())
        async with asyncio.timeout(5), session_factory() as observer:
            while not await observer.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks "
                    "WHERE locktype = 'transactionid' "
                    "AND transactionid::text = :xid AND NOT granted)"
                ),
                {"xid": winner_xid},
            ):
                assert not login_task.done(), login_task.result()
                await asyncio.sleep(0.01)

        if first_login_commits:
            await winner.commit()
        else:
            await winner.rollback()
        authorization_code = await asyncio.wait_for(login_task, 5)

        async with session_factory() as session:
            accounts = (
                await session.scalars(
                    select(Account).where(
                        account_table.c.provider == AccountProvider.KAKAO,
                        account_table.c.provider_subject == provider_subject,
                    )
                )
            ).all()
            assert len(accounts) == 1
            (account,) = accounts
            labels = (
                await session.scalars(
                    select(Label).where(label_table.c.account_id == account.id)
                )
            ).all()
            assert len(labels) == 5
            stored_code = await code_store(integration_redis, identity_config).find(
                hashlib.sha256(authorization_code.encode()).hexdigest()
            )
            assert stored_code is not None
            assert stored_code.account_id == account.id
            if first_login_commits:
                assert account.id == winner_account.id
                assert {label.id for label in labels} == {
                    label.id for label in winner_labels
                }
                assert account.last_authenticated_at == login_time
            else:
                assert account.id != winner_account.id
    finally:
        await winner.rollback()
        await winner.close()
        if login_task is not None and not login_task.done():
            login_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await login_task
        async with session_factory() as session:
            await session.execute(
                delete(account_table).where(
                    account_table.c.provider == AccountProvider.KAKAO,
                    account_table.c.provider_subject == provider_subject,
                )
            )
            await session.commit()

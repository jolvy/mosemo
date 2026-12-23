"""Identity test helpers: cleanup, sign-up dispatcher, tokens, and login sessions.

Tests without Redis use `issue_access_token` and `current_account_provider`:
the token's session ID is the account ID, and the provider's session store
answers that ID as the session's account. Tests with a real Redis create a
login session with `sign_in_session`.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import override
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import Delete, delete

from mosemo.identity.application.tokens import AuthenticateAccessToken, TokenService
from mosemo.identity.bootstrap import IdentityConfig
from mosemo.identity.domain.login_sessions import RefreshToken
from mosemo.identity.infrastructure.login_sessions import LoginSessionStore
from mosemo.identity.infrastructure.tables import accounts
from mosemo.identity.presentation.auth.router import (
    create_current_account_provider,
)
from mosemo.labels import bootstrap as labels_bootstrap
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.presentation.current_account import CurrentAccount


def delete_accounts(*account_ids: UUID) -> Delete:
    """Delete the accounts; their devices and labels cascade."""
    return delete(accounts).where(accounts.c.id.in_(account_ids))


def sign_up_dispatcher() -> EventDispatcher:
    """A dispatcher with the labels handlers that the API registers."""
    dispatcher = EventDispatcher()
    labels_bootstrap.register_handlers(dispatcher)
    return dispatcher


def token_service(config: IdentityConfig) -> TokenService:
    """The token service that an Identity built from this config uses."""
    return TokenService(
        secret_key=config.jwt_secret_key,
        issuer=config.jwt_issuer,
        audience=config.jwt_audience,
        access_token_ttl_seconds=config.access_token_ttl_seconds,
    )


def login_session_store(
    redis_client: Redis, config: IdentityConfig
) -> LoginSessionStore:
    """The login session store that an Identity built from this config uses."""
    return LoginSessionStore(
        redis_client, ttl=timedelta(seconds=config.refresh_token_ttl_seconds)
    )


def issue_access_token(config: IdentityConfig, account_id: UUID, now: datetime) -> str:
    """An access token whose session ID is the account ID, which
    `current_account_provider` accepts without Redis."""
    return token_service(config).issue_access_token(
        account_id, session_id=str(account_id), now=now
    )


class AccountIdSessions(LoginSessionStore):
    """Answers every session ID as the account ID it spells, without Redis."""

    def __init__(self, config: IdentityConfig) -> None:
        # The client is never used; creating it does not connect.
        super().__init__(
            Redis(), ttl=timedelta(seconds=config.refresh_token_ttl_seconds)
        )

    @override
    async def find_account(self, session_id: str) -> UUID | None:
        try:
            return UUID(session_id)
        except ValueError:
            return None


def current_account_provider(
    config: IdentityConfig,
) -> Callable[..., Awaitable[CurrentAccount]]:
    """The token-verifying current account provider over `AccountIdSessions`."""
    return create_current_account_provider(
        AuthenticateAccessToken(
            token_service=token_service(config), sessions=AccountIdSessions(config)
        )
    )


async def sign_in_session(
    redis_client: Redis, config: IdentityConfig, account_id: UUID, now: datetime
) -> tuple[str, str]:
    """Create a real login session of the account; return its access and
    refresh tokens."""
    refresh_token = RefreshToken.issue()
    await login_session_store(redis_client, config).create(
        refresh_token.session_id,
        account_id=account_id,
        refresh_digest=refresh_token.digest,
    )
    access_token = token_service(config).issue_access_token(
        account_id, session_id=refresh_token.session_id, now=now
    )
    return access_token, refresh_token.value

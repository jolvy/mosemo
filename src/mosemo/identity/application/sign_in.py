from collections.abc import Callable

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.application.ports import OAuthClient
from mosemo.identity.application.tokens import TokenPair, TokenService
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.authorization_codes import (
    NativeAuthCode,
    authorization_code_digest,
)
from mosemo.identity.domain.login_sessions import RefreshToken
from mosemo.identity.domain.oauth import OAuthClientError
from mosemo.identity.domain.pkce import create_code_challenge
from mosemo.identity.infrastructure.accounts import AccountRepository
from mosemo.identity.infrastructure.authorization_codes import AuthorizationCodeStore
from mosemo.identity.infrastructure.login_sessions import LoginSessionStore
from mosemo.identity.infrastructure.queries import AccountQuery
from mosemo.platform.database.transactions import read_snapshot, unit_of_work
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.application.use_case import UseCase


class OAuthAuthenticationError(Exception):
    pass


class InvalidAuthorizationCodeError(Exception):
    pass


class AccountDeletionPendingError(Exception):
    """The authorization code belongs to a deleted account."""


type OAuthClientResolver = Callable[[AccountProvider], OAuthClient]


class LogIn(UseCase):
    """Sign in through an OAuth provider and issue a one-time authorization code.

    A first sign-in creates the account and records `AccountCreated`; a later
    one updates the last authentication time. The code is stored after the
    account transaction commits.
    """

    def __init__(
        self,
        *,
        accounts: AccountRepository,
        auth_codes: AuthorizationCodeStore,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._auth_codes = auth_codes
        self._dispatcher = dispatcher
        self._clock = clock

    async def execute(
        self,
        db_session: AsyncSession,
        *,
        oauth_clients: OAuthClientResolver,
        provider: AccountProvider,
        code: str,
        code_challenge: str,
    ) -> str:
        """Raises `OAuthAuthenticationError`, or `SessionStoreUnavailableError`
        when the code cannot be stored."""
        oauth_client = oauth_clients(provider)
        try:
            provider_subject = await oauth_client.get_user_id(code=code)
        except OAuthClientError as exc:
            raise OAuthAuthenticationError from exc

        async with unit_of_work(db_session, self._dispatcher):
            account, created = await self._accounts.get_or_create(
                db_session,
                Account(provider=provider, provider_subject=provider_subject),
            )
            if created:
                account.mark_created()
            else:
                account.authenticate(now=self._clock())
        auth_code, authorization_code = NativeAuthCode.issue(
            account_id=account.id, code_challenge=code_challenge
        )
        await self._auth_codes.save(auth_code)
        return authorization_code


class ExchangeAuthorizationCode(UseCase):
    """Consume a one-time authorization code, create a login session for it,
    and issue its token pair."""

    def __init__(
        self,
        *,
        accounts: AccountQuery,
        auth_codes: AuthorizationCodeStore,
        sessions: LoginSessionStore,
        token_service: TokenService,
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._auth_codes = auth_codes
        self._sessions = sessions
        self._token_service = token_service
        self._clock = clock

    async def execute(
        self,
        db_session: AsyncSession,
        *,
        authorization_code: str,
        code_verifier: str,
    ) -> TokenPair:
        """Raises `InvalidAuthorizationCodeError`, `AccountDeletionPendingError`,
        or `SessionStoreUnavailableError`.

        A verifier mismatch and a deleted account keep the code. Only the
        request that deletes the code goes on; when the session cannot be
        created after that, the user signs in again.
        """
        try:
            code_challenge = create_code_challenge(code_verifier)
        except ValueError as exc:
            raise InvalidAuthorizationCodeError from exc

        code_digest = authorization_code_digest(authorization_code)
        stored = await self._auth_codes.find(code_digest)
        if stored is None or not stored.matches(code_challenge):
            raise InvalidAuthorizationCodeError
        async with read_snapshot(db_session):
            active = await self._accounts.exists(db_session, stored.account_id)
        if not active:
            raise AccountDeletionPendingError
        if not await self._auth_codes.consume(code_digest):
            raise InvalidAuthorizationCodeError
        refresh_token = RefreshToken.issue()
        await self._sessions.create(
            refresh_token.session_id,
            account_id=stored.account_id,
            refresh_digest=refresh_token.digest,
        )
        access_token = self._token_service.issue_access_token(
            stored.account_id,
            session_id=refresh_token.session_id,
            now=self._clock(),
        )
        return TokenPair(access_token=access_token, refresh_token=refresh_token.value)

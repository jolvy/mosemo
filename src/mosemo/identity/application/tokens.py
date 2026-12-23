from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import jwt
from jwt import InvalidTokenError
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.identity.domain.login_sessions import (
    InvalidRefreshTokenError,
    RefreshToken,
)
from mosemo.identity.infrastructure.login_sessions import LoginSessionStore, Rotation
from mosemo.identity.infrastructure.queries import AccountQuery
from mosemo.platform.database.transactions import read_snapshot
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.use_case import UseCase

JWT_ALGORITHM = "HS256"
REQUIRED_ACCESS_TOKEN_CLAIMS = [
    "sub",
    "sid",
    "iss",
    "aud",
    "iat",
    "exp",
    "jti",
    "token_type",
]


class InvalidAccessTokenError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class AccessTokenClaims:
    account_id: UUID
    session_id: str


@dataclass(frozen=True, slots=True)
class TokenPair:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)


class TokenService:
    def __init__(
        self,
        *,
        secret_key: str,
        issuer: str,
        audience: str,
        access_token_ttl_seconds: int,
    ) -> None:
        self._secret_key = secret_key
        self._issuer = issuer
        self._audience = audience
        self._access_token_ttl = timedelta(seconds=access_token_ttl_seconds)

    def issue_access_token(
        self, account_id: UUID, *, session_id: str, now: datetime
    ) -> str:
        return jwt.encode(
            {
                "sub": str(account_id),
                "sid": session_id,
                "iss": self._issuer,
                "aud": self._audience,
                "iat": now,
                "exp": now + self._access_token_ttl,
                "jti": str(uuid4()),
                "token_type": "access",
            },
            self._secret_key,
            algorithm=JWT_ALGORITHM,
        )

    def decode_access_token(self, token: str) -> AccessTokenClaims:
        """The signed claims; a token without `sid` (issued before login
        sessions) is invalid."""
        try:
            payload = jwt.decode(
                token,
                self._secret_key,
                algorithms=[JWT_ALGORITHM],
                audience=self._audience,
                issuer=self._issuer,
                options={
                    "require": REQUIRED_ACCESS_TOKEN_CLAIMS,
                    "strict_aud": True,
                },
            )
            if payload["token_type"] != "access":
                raise InvalidAccessTokenError
            subject = payload["sub"]
            session_id = payload["sid"]
            if not isinstance(subject, str) or not isinstance(session_id, str):
                raise InvalidAccessTokenError
            return AccessTokenClaims(account_id=UUID(subject), session_id=session_id)
        except (InvalidTokenError, KeyError, TypeError, ValueError) as exc:
            raise InvalidAccessTokenError from exc


async def _verified_claims(
    access_token: str, *, token_service: TokenService, sessions: LoginSessionStore
) -> AccessTokenClaims:
    claims = token_service.decode_access_token(access_token)
    if await sessions.find_account(claims.session_id) != claims.account_id:
        raise InvalidAccessTokenError
    return claims


class AuthenticateAccessToken(UseCase):
    """Verify the signature and expiry, then that the login session exists
    for the token's account; the database is not queried (ADR 0020)."""

    def __init__(
        self, *, token_service: TokenService, sessions: LoginSessionStore
    ) -> None:
        self._token_service = token_service
        self._sessions = sessions

    async def execute(self, access_token: str) -> UUID:
        """Raises `InvalidAccessTokenError`, or `SessionStoreUnavailableError`
        when the session cannot be checked."""
        claims = await _verified_claims(
            access_token, token_service=self._token_service, sessions=self._sessions
        )
        return claims.account_id


class Logout(UseCase):
    """Delete the access token's login session only; both of its tokens are
    rejected from the next request."""

    def __init__(
        self, *, token_service: TokenService, sessions: LoginSessionStore
    ) -> None:
        self._token_service = token_service
        self._sessions = sessions

    async def execute(self, access_token: str) -> None:
        claims = await _verified_claims(
            access_token, token_service=self._token_service, sessions=self._sessions
        )
        await self._sessions.delete(claims.session_id, account_id=claims.account_id)


class RefreshSession(UseCase):
    """Rotate the login session's refresh token and issue a new token pair.

    A refresh token already replaced deletes its session without a grace
    period; a deleted account's session is deleted too.
    """

    def __init__(
        self,
        *,
        token_service: TokenService,
        sessions: LoginSessionStore,
        accounts: AccountQuery,
        clock: Clock,
    ) -> None:
        self._token_service = token_service
        self._sessions = sessions
        self._accounts = accounts
        self._clock = clock

    async def execute(self, db_session: AsyncSession, refresh_token: str) -> TokenPair:
        """Raises `InvalidRefreshTokenError`, or `SessionStoreUnavailableError`."""
        presented = RefreshToken.parse(refresh_token)
        session_id = presented.session_id
        account_id = await self._sessions.find_account(session_id)
        if account_id is None:
            raise InvalidRefreshTokenError
        async with read_snapshot(db_session):
            active = await self._accounts.exists(db_session, account_id)
        if not active:
            await self._sessions.delete(session_id, account_id=account_id)
            raise InvalidRefreshTokenError
        rotated = presented.rotated()
        rotation = await self._sessions.rotate(
            session_id,
            account_id=account_id,
            previous_digest=presented.digest,
            next_digest=rotated.digest,
        )
        if rotation is not Rotation.ROTATED:
            raise InvalidRefreshTokenError
        access_token = self._token_service.issue_access_token(
            account_id, session_id=session_id, now=self._clock()
        )
        return TokenPair(access_token=access_token, refresh_token=rotated.value)

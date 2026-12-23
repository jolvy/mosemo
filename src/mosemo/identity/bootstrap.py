"""Identity assembly for the assembly roots: mapping, object graph, and routers."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Annotated

import httpx2
from fastapi import APIRouter, Depends
from redis.asyncio import Redis

from mosemo.identity.application.accounts import (
    AccountDirectory,
    ChangeAccountTimezone,
    GetAccount,
    RequestAccountDeletion,
)
from mosemo.identity.application.devices import DeviceDirectory, RegisterDevice
from mosemo.identity.application.ports import OAuthClient
from mosemo.identity.application.sign_in import (
    ExchangeAuthorizationCode,
    LogIn,
    OAuthClientResolver,
)
from mosemo.identity.application.tokens import (
    AuthenticateAccessToken,
    Logout,
    RefreshSession,
    TokenService,
)
from mosemo.identity.domain.accounts import AccountProvider
from mosemo.identity.infrastructure.accounts import AccountRepository
from mosemo.identity.infrastructure.authorization_codes import AuthorizationCodeStore
from mosemo.identity.infrastructure.devices import DeviceRepository
from mosemo.identity.infrastructure.kakao_client import KakaoClient
from mosemo.identity.infrastructure.login_sessions import LoginSessionStore
from mosemo.identity.infrastructure.queries import AccountQuery, DeviceQuery
from mosemo.identity.infrastructure.tables import map_tables
from mosemo.identity.presentation.accounts.router import (
    create_router as create_accounts_router,
)
from mosemo.identity.presentation.auth.router import (
    create_current_account_provider,
    create_oauth_router,
    create_token_router,
)
from mosemo.identity.presentation.devices.router import (
    create_router as create_devices_router,
)
from mosemo.identity.presentation.error_docs import ERROR_DOCS
from mosemo.platform.providers import get_http_client
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.presentation.current_account import CurrentAccount

__all__ = [
    "ERROR_DOCS",
    "Identity",
    "IdentityConfig",
    "create_account_directory",
    "create_device_directory",
    "create_kakao_client",
    "get_oauth_client",
    "kakao_client_provider",
    "map_tables",
    "oauth_client_resolver_provider",
]

HttpClientDep = Annotated[httpx2.AsyncClient, Depends(get_http_client)]


@dataclass(frozen=True, kw_only=True)
class IdentityConfig:
    """Identity settings that the assembly root reads and validates."""

    kakao_rest_api_key: str
    kakao_client_secret: str = field(repr=False)
    kakao_redirect_uri: str
    jwt_secret_key: str = field(repr=False)
    jwt_issuer: str
    jwt_audience: str
    access_token_ttl_seconds: int
    refresh_token_ttl_seconds: int
    authorization_code_ttl_seconds: int
    macos_callback_uri: str
    secure_cookies: bool


def create_kakao_client(
    config: IdentityConfig, *, http_client: httpx2.AsyncClient
) -> KakaoClient:
    return KakaoClient(
        http_client=http_client,
        rest_api_key=config.kakao_rest_api_key,
        client_secret=config.kakao_client_secret,
        redirect_uri=config.kakao_redirect_uri,
    )


def kakao_client_provider(
    config: IdentityConfig,
) -> Callable[[httpx2.AsyncClient], OAuthClient]:
    """A per-request dependency that builds the Kakao client for login."""

    def kakao_client(http_client: HttpClientDep) -> OAuthClient:
        return create_kakao_client(config, http_client=http_client)

    return kakao_client


def get_oauth_client(
    provider: AccountProvider,
    config: IdentityConfig,
    *,
    http_client: httpx2.AsyncClient,
) -> OAuthClient:
    assert isinstance(provider, AccountProvider)
    if provider is AccountProvider.KAKAO:
        return create_kakao_client(config, http_client=http_client)


def oauth_client_resolver_provider(
    config: IdentityConfig,
) -> Callable[[httpx2.AsyncClient], OAuthClientResolver]:
    """A per-request dependency that resolves OAuth clients for the callback."""

    def oauth_client_resolver(http_client: HttpClientDep) -> OAuthClientResolver:
        def resolve(provider: AccountProvider) -> OAuthClient:
            return get_oauth_client(provider, config, http_client=http_client)

        return resolve

    return oauth_client_resolver


def create_account_directory() -> AccountDirectory:
    return AccountDirectory(accounts=AccountQuery(), account_rows=AccountRepository())


def create_device_directory() -> DeviceDirectory:
    return DeviceDirectory(devices=DeviceQuery())


class Identity:
    """Stateless identity objects built once when an assembly root starts.

    `redis_client` holds the login sessions and authorization codes; the
    assembly root creates and closes it (ADR 0020).
    """

    def __init__(
        self,
        *,
        dispatcher: EventDispatcher,
        clock: Clock,
        config: IdentityConfig,
        redis_client: Redis,
    ) -> None:
        self.config = config
        self.token_service = TokenService(
            secret_key=config.jwt_secret_key,
            issuer=config.jwt_issuer,
            audience=config.jwt_audience,
            access_token_ttl_seconds=config.access_token_ttl_seconds,
        )
        self.get_login_client = kakao_client_provider(config)
        self.get_oauth_clients = oauth_client_resolver_provider(config)
        accounts = AccountRepository()
        auth_codes = AuthorizationCodeStore(
            redis_client,
            ttl=timedelta(seconds=config.authorization_code_ttl_seconds),
        )
        sessions = LoginSessionStore(
            redis_client, ttl=timedelta(seconds=config.refresh_token_ttl_seconds)
        )
        self.authenticate_access_token = AuthenticateAccessToken(
            token_service=self.token_service, sessions=sessions
        )
        self.account_directory = create_account_directory()
        self.device_directory = create_device_directory()
        self.get_account = GetAccount(accounts=accounts)
        # No router yet; a timezone API attaches one to this use case.
        self.change_account_timezone = ChangeAccountTimezone(
            accounts=accounts, dispatcher=dispatcher
        )
        self.request_account_deletion = RequestAccountDeletion(
            accounts=accounts, sessions=sessions, dispatcher=dispatcher, clock=clock
        )
        self.register_device = RegisterDevice(
            accounts=self.account_directory,
            devices=DeviceRepository(),
            dispatcher=dispatcher,
        )
        self.log_in = LogIn(
            accounts=accounts,
            auth_codes=auth_codes,
            dispatcher=dispatcher,
            clock=clock,
        )
        self.exchange_authorization_code = ExchangeAuthorizationCode(
            accounts=AccountQuery(),
            auth_codes=auth_codes,
            sessions=sessions,
            token_service=self.token_service,
            clock=clock,
        )
        self.refresh_session = RefreshSession(
            token_service=self.token_service,
            sessions=sessions,
            accounts=AccountQuery(),
            clock=clock,
        )
        self.logout = Logout(token_service=self.token_service, sessions=sessions)

    def auth_router(self) -> APIRouter:
        router = APIRouter()
        router.include_router(
            create_oauth_router(
                log_in=self.log_in,
                get_login_client=self.get_login_client,
                get_oauth_clients=self.get_oauth_clients,
                macos_callback_uri=self.config.macos_callback_uri,
                secure_cookies=self.config.secure_cookies,
            )
        )
        router.include_router(
            create_token_router(
                exchange_authorization_code=self.exchange_authorization_code,
                refresh_session=self.refresh_session,
                logout=self.logout,
                access_token_ttl_seconds=self.config.access_token_ttl_seconds,
            )
        )
        return router

    def current_account_provider(self) -> Callable[..., Awaitable[CurrentAccount]]:
        return create_current_account_provider(self.authenticate_access_token)

    def accounts_router(self) -> APIRouter:
        return create_accounts_router(
            get_account=self.get_account,
            request_account_deletion=self.request_account_deletion,
        )

    def devices_router(self) -> APIRouter:
        return create_devices_router(register_device=self.register_device)

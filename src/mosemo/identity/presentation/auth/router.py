import logging
import secrets
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Cookie, Depends, Query, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials

from mosemo.identity.application.ports import OAuthClient
from mosemo.identity.application.sign_in import (
    AccountDeletionPendingError,
    ExchangeAuthorizationCode,
    InvalidAuthorizationCodeError,
    LogIn,
    OAuthAuthenticationError,
    OAuthClientResolver,
)
from mosemo.identity.application.tokens import (
    AuthenticateAccessToken,
    InvalidAccessTokenError,
    Logout,
    RefreshSession,
    TokenPair,
)
from mosemo.identity.domain.accounts import AccountProvider
from mosemo.identity.domain.login_sessions import (
    InvalidRefreshTokenError,
    SessionStoreUnavailableError,
)
from mosemo.identity.domain.pkce import (
    PKCE_CODE_CHALLENGE_PATTERN,
    is_valid_code_challenge,
)
from mosemo.identity.presentation.auth.schemas import (
    KakaoCallback,
    RefreshRequest,
    TokenRequest,
    TokenResponse,
)
from mosemo.identity.presentation.dependencies import SessionDep
from mosemo.identity.presentation.errors import IdentityErrorCode
from mosemo.shared.errors import ApiException, CommonErrorCode
from mosemo.shared.openapi import api_error_responses
from mosemo.shared.presentation.current_account import (
    BearerCredentialsDep,
    CurrentAccount,
    CurrentAccountDep,
)
from mosemo.shared.presentation.responses import error_response

logger = logging.getLogger(__name__)


STATE_COOKIE = "kakao_oauth_state"
PKCE_CHALLENGE_COOKIE = "kakao_oauth_pkce_challenge"
OAUTH_COOKIE_PATH = "/api/v1/auth/kakao"
OAUTH_COOKIE_MAX_AGE_SECONDS = 600


def _prevent_caching(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _set_oauth_cookie(
    response: RedirectResponse,
    *,
    key: str,
    value: str,
    secure: bool,
) -> None:
    response.set_cookie(
        key=key,
        value=value,
        max_age=OAUTH_COOKIE_MAX_AGE_SECONDS,
        httponly=True,
        secure=secure,
        samesite="lax",
        path=OAUTH_COOKIE_PATH,
    )


def _clear_oauth_cookies(
    response: Response,
    *,
    secure: bool,
) -> None:
    for key in (STATE_COOKIE, PKCE_CHALLENGE_COOKIE):
        response.delete_cookie(
            key=key,
            httponly=True,
            secure=secure,
            samesite="lax",
            path=OAUTH_COOKIE_PATH,
        )


def _app_redirect(callback_uri: str, **query: str) -> RedirectResponse:
    return RedirectResponse(
        url=f"{callback_uri}?{urlencode(query)}",
        status_code=status.HTTP_302_FOUND,
    )


def _invalid_state_response() -> JSONResponse:
    return error_response(IdentityErrorCode.AUTH_INVALID_OAUTH_CONTEXT)


def _session_unavailable_response() -> JSONResponse:
    return error_response(
        IdentityErrorCode.AUTH_SESSION_UNAVAILABLE, headers={"Retry-After": "1"}
    )


def _finalize_oauth_callback_response(
    response: Response,
    *,
    secure: bool,
) -> None:
    _prevent_caching(response)
    _clear_oauth_cookies(response, secure=secure)


_NO_STORE_HEADERS = {
    "Cache-Control": {
        "description": "응답을 저장하지 않도록 no-store로 설정됩니다.",
        "schema": {"type": "string", "const": "no-store"},
    },
    "Pragma": {
        "description": "이전 HTTP 캐시와의 호환을 위해 no-cache로 설정됩니다.",
        "schema": {"type": "string", "const": "no-cache"},
    },
}
_RETRY_AFTER_HEADER = {
    "Retry-After": {
        "description": "같은 요청을 재시도하기 전 대기할 초입니다.",
        "schema": {"type": "string", "const": "1"},
    }
}

LOGIN_RESPONSES = {
    status.HTTP_302_FOUND: {
        "headers": {
            "Location": {
                "description": "Kakao 인증 화면의 URL입니다.",
                "schema": {"type": "string", "format": "uri"},
            },
            "Set-Cookie": {
                "description": (
                    "10분 동안 유지되는 HttpOnly state 및 PKCE challenge "
                    "쿠키입니다. 운영 환경에서는 Secure 속성도 사용합니다."
                ),
                "schema": {"type": "string"},
            },
            "Cache-Control": {
                "description": "응답을 저장하지 않도록 no-store로 설정됩니다.",
                "schema": {"type": "string", "const": "no-store"},
            },
            "Pragma": {
                "description": "이전 HTTP 캐시와의 호환을 위해 no-cache로 설정됩니다.",
                "schema": {"type": "string", "const": "no-cache"},
            },
        }
    },
    **api_error_responses(
        CommonErrorCode.INVALID_ARGUMENT,
    ),
}

CALLBACK_RESPONSES = {
    status.HTTP_302_FOUND: {
        "headers": {
            "Location": {
                "description": (
                    "성공 시 code, 실패 시 access_denied 또는 "
                    "authentication_failed를 포함하는 macOS custom scheme URI입니다."
                ),
                "schema": {"type": "string", "format": "uri"},
            },
            "Set-Cookie": {
                "description": "state 및 PKCE challenge 쿠키를 즉시 만료시킵니다.",
                "schema": {"type": "string"},
            },
            "Cache-Control": {
                "description": "응답을 저장하지 않도록 no-store로 설정됩니다.",
                "schema": {"type": "string", "const": "no-store"},
            },
            "Pragma": {
                "description": "이전 HTTP 캐시와의 호환을 위해 no-cache로 설정됩니다.",
                "schema": {"type": "string", "const": "no-cache"},
            },
        }
    },
    **api_error_responses(
        IdentityErrorCode.AUTH_INVALID_OAUTH_CONTEXT,
        IdentityErrorCode.AUTH_SESSION_UNAVAILABLE,
        headers={
            status_code: {
                "Set-Cookie": {
                    "description": "state 및 PKCE challenge 쿠키를 즉시 만료시킵니다.",
                    "schema": {"type": "string"},
                },
                **_NO_STORE_HEADERS,
                **(
                    _RETRY_AFTER_HEADER
                    if status_code == status.HTTP_503_SERVICE_UNAVAILABLE
                    else {}
                ),
            }
            for status_code in (
                status.HTTP_400_BAD_REQUEST,
                status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        },
    ),
}

TOKEN_RESPONSES = {
    status.HTTP_200_OK: {"headers": _NO_STORE_HEADERS},
    **api_error_responses(
        IdentityErrorCode.AUTH_INVALID_AUTHORIZATION_CODE,
        IdentityErrorCode.AUTH_ACCOUNT_DELETION_PENDING,
        CommonErrorCode.INVALID_ARGUMENT,
        IdentityErrorCode.AUTH_SESSION_UNAVAILABLE,
        headers={status.HTTP_503_SERVICE_UNAVAILABLE: _RETRY_AFTER_HEADER},
    ),
}

REFRESH_RESPONSES = {
    status.HTTP_200_OK: {"headers": _NO_STORE_HEADERS},
    **api_error_responses(
        IdentityErrorCode.AUTH_INVALID_REFRESH_TOKEN,
        CommonErrorCode.INVALID_ARGUMENT,
        IdentityErrorCode.AUTH_SESSION_UNAVAILABLE,
        headers={status.HTTP_503_SERVICE_UNAVAILABLE: _RETRY_AFTER_HEADER},
    ),
}

# The 503 of a Bearer operation is added by the assembly root's OpenAPI.
LOGOUT_RESPONSES = api_error_responses(CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN)


class OAuthCookies:
    """The OAuth state and PKCE challenge cookies that the login step set."""

    def __init__(
        self,
        state_cookie: Annotated[
            str | None,
            Cookie(
                alias=STATE_COOKIE,
                description="로그인 시작 시 서버가 저장한 OAuth state 쿠키입니다.",
            ),
        ] = None,
        pkce_challenge_cookie: Annotated[
            str | None,
            Cookie(
                alias=PKCE_CHALLENGE_COOKIE,
                description="로그인 시작 시 서버가 저장한 PKCE code challenge 쿠키입니다.",
            ),
        ] = None,
    ) -> None:
        self.state = state_cookie
        self.pkce_challenge = pkce_challenge_cookie


def _is_same_state(state: str, state_cookie: str) -> bool:
    """Compare in constant time; a non-ASCII value never matches because
    `secrets.compare_digest` accepts only ASCII strings."""
    return (
        state.isascii()
        and state_cookie.isascii()
        and secrets.compare_digest(state, state_cookie)
    )


def _checked_callback(
    kakao_callback: KakaoCallback, cookies: OAuthCookies, *, callback_uri: str
) -> Response | tuple[str, str]:
    """Return the provider code and PKCE challenge to sign in with, or the
    response for a callback that must not sign in."""
    state_cookie = cookies.state
    pkce_challenge_cookie = cookies.pkce_challenge
    if (
        kakao_callback.state is None
        or state_cookie is None
        or pkce_challenge_cookie is None
        or not is_valid_code_challenge(pkce_challenge_cookie)
        or not _is_same_state(kakao_callback.state, state_cookie)
    ):
        return _invalid_state_response()
    if kakao_callback.error is not None:
        public_error = (
            "access_denied"
            if kakao_callback.error == "access_denied"
            else "authentication_failed"
        )
        if public_error == "access_denied":
            logger.info("Kakao authorization cancelled")
        else:
            logger.warning("Kakao authorization failed")
        return _app_redirect(callback_uri, error=public_error)
    if kakao_callback.code is None:
        return _app_redirect(callback_uri, error="authentication_failed")
    return kakao_callback.code, pkce_challenge_cookie


def create_current_account_provider(
    authenticate: AuthenticateAccessToken,
) -> Callable[..., Awaitable[CurrentAccount]]:
    async def get_token_current_account(
        credentials: BearerCredentialsDep,
    ) -> CurrentAccount:
        """Current account provider: the access token and its login session
        (ADR 0020).

        It checks the signature and expiry, then the login session in Redis,
        and does not query the database.
        """
        if credentials is None:
            raise ApiException(CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN)

        try:
            account_id = await authenticate.execute(credentials.credentials)
        except InvalidAccessTokenError as exc:
            raise ApiException(CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN) from exc
        except SessionStoreUnavailableError as exc:
            raise ApiException(IdentityErrorCode.AUTH_SESSION_UNAVAILABLE) from exc

        return CurrentAccount(account_id=account_id)

    return get_token_current_account


def create_oauth_router(
    *,
    log_in: LogIn,
    get_login_client: Callable[..., OAuthClient],
    get_oauth_clients: Callable[..., OAuthClientResolver],
    macos_callback_uri: str,
    secure_cookies: bool,
) -> APIRouter:
    """Build the Kakao login and callback routes.

    The providers resolve OAuth clients per request.
    """
    router = APIRouter()

    @router.get(
        "/kakao/login",
        operation_id="authKakaoLogin",
        status_code=status.HTTP_302_FOUND,
        response_class=RedirectResponse,
        summary="Kakao 로그인 시작",
        description=(
            "macOS 앱이 생성한 PKCE code challenge를 저장하고 "
            "Kakao 인증 화면으로 이동시킵니다."
        ),
        response_description="Kakao 인증 화면으로 이동하는 리다이렉트 응답입니다.",
        responses=LOGIN_RESPONSES,
    )
    def login(
        kakao_client: Annotated[OAuthClient, Depends(get_login_client)],
        *,
        code_challenge: Annotated[
            str,
            Query(
                pattern=PKCE_CODE_CHALLENGE_PATTERN,
                description=(
                    "macOS 앱이 code_verifier로부터 S256 방식으로 생성한 "
                    "PKCE code challenge입니다."
                ),
            ),
        ],
        code_challenge_method: Annotated[
            Literal["S256"],
            Query(description="PKCE code challenge 생성 방식이며 S256으로 고정됩니다."),
        ],
    ) -> RedirectResponse:
        state = secrets.token_urlsafe(32)
        response = RedirectResponse(
            url=kakao_client.create_authorization_url(state=state),
            status_code=status.HTTP_302_FOUND,
        )
        _prevent_caching(response)
        _set_oauth_cookie(
            response, key=STATE_COOKIE, value=state, secure=secure_cookies
        )
        _set_oauth_cookie(
            response,
            key=PKCE_CHALLENGE_COOKIE,
            value=code_challenge,
            secure=secure_cookies,
        )
        return response

    @router.get(
        "/kakao/callback",
        operation_id="authKakaoCallback",
        status_code=status.HTTP_302_FOUND,
        response_class=RedirectResponse,
        summary="Kakao 로그인 callback 처리",
        description=(
            "Kakao 인증 결과와 로그인 요청의 state 및 PKCE 쿠키를 검증합니다. "
            "성공하면 일회용 인증 코드를, 실패하면 공개 오류 코드를 macOS 앱에 전달합니다. "
            "로그인 세션 저장소를 사용할 수 없으면 리다이렉트하지 않고 503 JSON을 "
            "반환합니다."
        ),
        response_description="인증 결과를 macOS 앱에 전달하는 리다이렉트 응답입니다.",
        responses=CALLBACK_RESPONSES,
    )
    async def callback(
        db_session: SessionDep,
        *,
        oauth_clients: Annotated[OAuthClientResolver, Depends(get_oauth_clients)],
        kakao_callback: Annotated[KakaoCallback, Query()],
        cookies: Annotated[OAuthCookies, Depends()],
    ):
        checked = _checked_callback(
            kakao_callback, cookies, callback_uri=macos_callback_uri
        )
        if isinstance(checked, Response):
            response = checked
        else:
            code, code_challenge = checked
            try:
                authorization_code = await log_in.execute(
                    db_session,
                    oauth_clients=oauth_clients,
                    provider=AccountProvider.KAKAO,
                    code=code,
                    code_challenge=code_challenge,
                )
            except OAuthAuthenticationError:
                logger.exception("Kakao authentication failed")
                response = _app_redirect(
                    macos_callback_uri, error="authentication_failed"
                )
            except SessionStoreUnavailableError:
                logger.warning("Native authorization code could not be stored")
                response = _session_unavailable_response()
            except Exception:
                logger.exception("Native authorization code issuance failed")
                response = _app_redirect(
                    macos_callback_uri, error="authentication_failed"
                )
            else:
                response = _app_redirect(macos_callback_uri, code=authorization_code)

        _finalize_oauth_callback_response(response, secure=secure_cookies)
        return response

    return router


def _token_response(
    response: Response, tokens: TokenPair, *, expires_in: int
) -> TokenResponse:
    _prevent_caching(response)
    return TokenResponse(
        access_token=tokens.access_token,
        expires_in=expires_in,
        refresh_token=tokens.refresh_token,
    )


def create_token_router(
    *,
    exchange_authorization_code: ExchangeAuthorizationCode,
    refresh_session: RefreshSession,
    logout: Logout,
    access_token_ttl_seconds: int,
) -> APIRouter:
    """Build the routes that issue, refresh, and end a login session's tokens."""
    router = APIRouter()

    @router.post(
        "/token",
        operation_id="authExchangeToken",
        response_model=TokenResponse,
        summary="액세스 토큰 발급",
        description=(
            "Kakao 로그인 callback에서 발급한 일회용 인증 코드와 "
            "PKCE code verifier를 검증한 뒤 로그인 세션을 만들고 "
            "Mosemo 액세스 토큰과 refresh token을 발급합니다. "
            "인증 코드의 계정이 삭제됨이면 토큰을 발급하지 않고 403을 반환합니다."
        ),
        response_description="Mosemo Bearer 액세스 토큰과 refresh token입니다.",
        responses=TOKEN_RESPONSES,
    )
    async def exchange_token(
        request: TokenRequest,
        db_session: SessionDep,
        *,
        response: Response,
    ) -> TokenResponse:
        try:
            tokens = await exchange_authorization_code.execute(
                db_session,
                authorization_code=request.code,
                code_verifier=request.code_verifier,
            )
        except InvalidAuthorizationCodeError as exc:
            raise ApiException(
                IdentityErrorCode.AUTH_INVALID_AUTHORIZATION_CODE
            ) from exc
        except AccountDeletionPendingError as exc:
            raise ApiException(IdentityErrorCode.AUTH_ACCOUNT_DELETION_PENDING) from exc
        except SessionStoreUnavailableError as exc:
            raise ApiException(IdentityErrorCode.AUTH_SESSION_UNAVAILABLE) from exc

        return _token_response(response, tokens, expires_in=access_token_ttl_seconds)

    @router.post(
        "/refresh",
        operation_id="authRefresh",
        response_model=TokenResponse,
        summary="토큰 갱신",
        description=(
            "refresh token으로 로그인 세션의 새 액세스 토큰과 refresh token을 "
            "발급하고 로그인 세션을 30일 연장합니다. 보낸 refresh token은 더 쓸 수 "
            "없으며, 이미 교체된 refresh token을 다시 보내면 로그인 세션을 끝내고 "
            "401을 반환합니다."
        ),
        response_description="Mosemo Bearer 액세스 토큰과 새 refresh token입니다.",
        responses=REFRESH_RESPONSES,
    )
    async def refresh(
        request: RefreshRequest,
        db_session: SessionDep,
        *,
        response: Response,
    ) -> TokenResponse:
        try:
            tokens = await refresh_session.execute(db_session, request.refresh_token)
        except InvalidRefreshTokenError as exc:
            raise ApiException(IdentityErrorCode.AUTH_INVALID_REFRESH_TOKEN) from exc
        except SessionStoreUnavailableError as exc:
            raise ApiException(IdentityErrorCode.AUTH_SESSION_UNAVAILABLE) from exc

        return _token_response(response, tokens, expires_in=access_token_ttl_seconds)

    @router.post(
        "/logout",
        operation_id="authLogout",
        status_code=status.HTTP_204_NO_CONTENT,
        response_class=Response,
        summary="로그아웃",
        description=(
            "Bearer 액세스 토큰의 로그인 세션만 끝냅니다. 다음 요청부터 그 "
            "로그인 세션의 액세스 토큰과 refresh token은 401을 받습니다. "
            "이미 처리 중인 요청은 끊지 않습니다."
        ),
        response_description="로그인 세션을 끝냈습니다. 본문은 없습니다.",
        responses=LOGOUT_RESPONSES,
    )
    async def log_out(
        _current_account: CurrentAccountDep, credentials: BearerCredentialsDep
    ) -> None:
        # The provider has verified the token and its session; the session ID
        # is read from the same token.
        try:
            await logout.execute(_bearer_token(credentials))
        except InvalidAccessTokenError as exc:
            raise ApiException(CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN) from exc
        except SessionStoreUnavailableError as exc:
            raise ApiException(IdentityErrorCode.AUTH_SESSION_UNAVAILABLE) from exc

    return router


def _bearer_token(credentials: HTTPAuthorizationCredentials | None) -> str:
    if credentials is None:
        raise ApiException(CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN)
    return credentials.credentials

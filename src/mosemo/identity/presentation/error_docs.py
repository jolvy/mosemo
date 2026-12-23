from collections.abc import Mapping

from mosemo.identity.presentation.errors import IdentityErrorCode
from mosemo.shared.errors import ApiErrorCode
from mosemo.shared.openapi import ErrorDocs

ERROR_DOCS: Mapping[ApiErrorCode, ErrorDocs] = {
    IdentityErrorCode.AUTH_INVALID_AUTHORIZATION_CODE: ErrorDocs(
        summary="Invalid authorization code",
        description="authorization code 또는 PKCE 검증에 실패했습니다.",
    ),
    IdentityErrorCode.AUTH_INVALID_OAUTH_CONTEXT: ErrorDocs(
        summary="Invalid OAuth context",
        description="OAuth login context가 유효하지 않습니다.",
    ),
    IdentityErrorCode.AUTH_ACCOUNT_BUSY: ErrorDocs(
        summary="Account busy",
        description="계정 잠금을 3초 안에 얻지 못했습니다. Retry-After 초 뒤 같은 요청을 재시도합니다.",
    ),
    IdentityErrorCode.AUTH_ACCOUNT_DELETION_PENDING: ErrorDocs(
        summary="Account deletion pending",
        description="인증 코드의 계정이 삭제됨입니다. 액세스 토큰을 발급하지 않습니다.",
    ),
    IdentityErrorCode.AUTH_INVALID_REFRESH_TOKEN: ErrorDocs(
        summary="Invalid refresh token",
        description=(
            "refresh token의 형식이 잘못되었거나, 로그인 세션이 없거나 만료되었거나, "
            "이미 교체된 refresh token을 다시 보냈거나, 계정이 삭제됨입니다. "
            "다시 로그인합니다."
        ),
    ),
    IdentityErrorCode.AUTH_SESSION_UNAVAILABLE: ErrorDocs(
        summary="Login session store unavailable",
        description=(
            "로그인 세션 저장소를 사용할 수 없습니다. 토큰을 지우지 않고 "
            "Retry-After 초 뒤 같은 요청을 재시도합니다."
        ),
    ),
}

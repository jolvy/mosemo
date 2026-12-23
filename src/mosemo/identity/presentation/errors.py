from mosemo.shared.errors import ApiErrorCode, ErrorSpec


class IdentityErrorCode(ApiErrorCode):
    AUTH_INVALID_AUTHORIZATION_CODE = ErrorSpec(
        code=400,
        message="Invalid or expired authorization code",
    )
    AUTH_INVALID_OAUTH_CONTEXT = ErrorSpec(
        code=400,
        message="Invalid or expired OAuth login context",
    )
    AUTH_ACCOUNT_BUSY = ErrorSpec(
        code=503,
        message="Account is busy",
    )
    AUTH_ACCOUNT_DELETION_PENDING = ErrorSpec(
        code=403,
        message="Account deletion is in progress",
    )
    AUTH_INVALID_REFRESH_TOKEN = ErrorSpec(
        code=401,
        message="Invalid or expired refresh token",
    )
    AUTH_SESSION_UNAVAILABLE = ErrorSpec(
        code=503,
        message="Login session store is unavailable",
    )

from fastapi import APIRouter, Response, status

from mosemo.identity.application.accounts import (
    AccountNotFoundError,
    GetAccount,
    RequestAccountDeletion,
)
from mosemo.identity.domain.accounts import AccountAlreadyDeletedError, AccountBusyError
from mosemo.identity.presentation.accounts.schemas import AccountResponse
from mosemo.identity.presentation.dependencies import SessionDep
from mosemo.identity.presentation.errors import IdentityErrorCode
from mosemo.shared.errors import ApiException, CommonErrorCode
from mosemo.shared.openapi import api_error_responses
from mosemo.shared.presentation.current_account import CurrentAccountDep


def create_router(
    *, get_account: GetAccount, request_account_deletion: RequestAccountDeletion
) -> APIRouter:
    router = APIRouter(prefix="/accounts")

    @router.get(
        "/me",
        operation_id="accountsGetMe",
        response_model=AccountResponse,
        summary="현재 계정 조회",
        description="Bearer 액세스 토큰으로 인증된 Mosemo 계정 정보를 조회합니다.",
        response_description="현재 인증된 계정의 공개 정보입니다.",
        responses=api_error_responses(
            CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN,
        ),
    )
    async def get_me(
        current_account: CurrentAccountDep,
        db_session: SessionDep,
    ) -> AccountResponse:
        try:
            account = await get_account.execute(db_session, current_account.account_id)
        except AccountNotFoundError as exc:
            raise ApiException(CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN) from exc
        return AccountResponse.from_account(account)

    @router.delete(
        "/me",
        operation_id="accountsDeleteMe",
        status_code=status.HTTP_204_NO_CONTENT,
        response_class=Response,
        summary="현재 계정 삭제 요청",
        description="Bearer 액세스 토큰으로 인증된 Mosemo 계정을 삭제됨으로 표시하고 요청 시각을 기록합니다. 이미 삭제됨인 계정은 401을 반환합니다. 계정 잠금을 3초 안에 얻지 못하면 503과 Retry-After: 1을 반환합니다.",
        response_description="삭제 요청을 기록했습니다. 본문은 없습니다.",
        responses=api_error_responses(
            CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN,
            IdentityErrorCode.AUTH_ACCOUNT_BUSY,
            headers={
                503: {
                    "Retry-After": {
                        "description": "같은 요청을 재시도하기 전 대기할 초입니다.",
                        "schema": {"type": "string", "const": "1"},
                    }
                }
            },
        ),
    )
    async def delete_me(
        current_account: CurrentAccountDep,
        db_session: SessionDep,
    ) -> None:
        try:
            await request_account_deletion.execute(
                db_session, current_account.account_id
            )
        except (AccountNotFoundError, AccountAlreadyDeletedError) as exc:
            raise ApiException(CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN) from exc
        except AccountBusyError as exc:
            raise ApiException(IdentityErrorCode.AUTH_ACCOUNT_BUSY) from exc

    return router

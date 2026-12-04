from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Path, Response, status

from mosemo.agent.application.conversations import (
    DeleteConversation,
    GetConversation,
    ListConversations,
)
from mosemo.agent.application.questions import AskQuestion
from mosemo.agent.domain.answers import (
    AnswerUnavailableError,
    ConversationNotFoundError,
    UsageDeniedError,
)
from mosemo.agent.domain.conversations import (
    ConversationBusyError,
    QuestionConflictError,
)
from mosemo.agent.presentation.dependencies import SessionDep
from mosemo.agent.presentation.errors import AgentErrorCode
from mosemo.agent.presentation.mappers import AgentMapper
from mosemo.agent.presentation.schemas import (
    ConversationResponse,
    ConversationSummaryResponse,
    QuestionRequest,
    QuestionResponse,
)
from mosemo.identity.public import AccountNotFoundError
from mosemo.shared.errors import ApiErrorCode, ApiException, CommonErrorCode
from mosemo.shared.openapi import api_error_responses
from mosemo.shared.presentation.current_account import CurrentAccountDep

ERROR_CODES: dict[type[Exception], ApiErrorCode] = {
    ConversationNotFoundError: AgentErrorCode.AGENT_CONVERSATION_NOT_FOUND,
    QuestionConflictError: AgentErrorCode.AGENT_QUESTION_CONFLICT,
    ConversationBusyError: AgentErrorCode.AGENT_CONVERSATION_BUSY,
    UsageDeniedError: AgentErrorCode.AGENT_USAGE_DENIED,
    AnswerUnavailableError: AgentErrorCode.AGENT_ANSWER_UNAVAILABLE,
    AccountNotFoundError: CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN,
}
NO_STORE_HEADER = {
    "Cache-Control": {
        "description": "응답을 저장하지 않도록 no-store로 설정됩니다.",
        "schema": {"type": "string", "const": "no-store"},
    }
}
ConversationIdPath = Annotated[UUID, Path(description="대화 식별자입니다.")]


def _responses(success: int, *errors: ApiErrorCode) -> dict[int | str, dict[str, Any]]:
    """The route sets `Cache-Control: no-store` on success; the assembly
    root's exception handlers set it on errors and its OpenAPI documents it
    there."""
    return {
        success: {"headers": NO_STORE_HEADER},
        **api_error_responses(CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN, *errors),
    }


@contextmanager
def api_errors() -> Iterator[None]:
    """Translate the agent errors to public error codes."""
    try:
        yield
    except tuple(ERROR_CODES) as exc:
        raise ApiException(ERROR_CODES[type(exc)]) from exc


def create_router(
    *,
    ask_question: AskQuestion,
    list_conversations: ListConversations,
    get_conversation: GetConversation,
    delete_conversation: DeleteConversation,
) -> APIRouter:
    router = APIRouter()
    mapper = AgentMapper()

    @router.post(
        "/questions",
        operation_id="agentQuestionsAsk",
        response_model=QuestionResponse,
        summary="에이전트에게 질문",
        description=(
            "질문의 답변을 만들어 질문과 함께 대화에 저장한 뒤 한 번에 반환합니다. "
            "`conversationId`가 null이면 새 대화를 만들고 첫 질문 본문을 제목으로 "
            "씁니다. 같은 `id`·본문·`conversationId`의 재전송은 모델을 다시 부르지 "
            "않고 저장된 질문·답변을 반환합니다. 응답 전에 연결이 끊겨도 답변은 "
            "저장됩니다."
        ),
        responses=_responses(
            status.HTTP_200_OK,
            AgentErrorCode.AGENT_USAGE_DENIED,
            AgentErrorCode.AGENT_CONVERSATION_NOT_FOUND,
            AgentErrorCode.AGENT_QUESTION_CONFLICT,
            AgentErrorCode.AGENT_CONVERSATION_BUSY,
            CommonErrorCode.INVALID_ARGUMENT,
            AgentErrorCode.AGENT_ANSWER_UNAVAILABLE,
        ),
    )
    async def ask_question_route(
        body: QuestionRequest,
        response: Response,
        *,
        db_session: SessionDep,
        account: CurrentAccountDep,
    ) -> QuestionResponse:
        with api_errors():
            answered = await ask_question.execute(
                db_session, mapper.to_entity(body, account_id=account.account_id)
            )
        response.headers["Cache-Control"] = "no-store"
        return mapper.to_question_response(answered)

    @router.get(
        "/conversations",
        operation_id="agentConversationsList",
        response_model=list[ConversationSummaryResponse],
        summary="대화 목록 조회",
        description=(
            "답변을 받은 질문이 있는 대화 전체를 마지막 질문 시각 내림차순으로 "
            "반환합니다."
        ),
        response_description="계정의 대화 배열입니다.",
        responses=_responses(status.HTTP_200_OK),
    )
    async def list_conversations_route(
        response: Response,
        *,
        db_session: SessionDep,
        account: CurrentAccountDep,
    ) -> list[ConversationSummaryResponse]:
        with api_errors():
            summaries = await list_conversations.execute(db_session, account.account_id)
        response.headers["Cache-Control"] = "no-store"
        return [mapper.to_summary_response(summary) for summary in summaries]

    @router.get(
        "/conversations/{conversation_id}",
        operation_id="agentConversationGet",
        response_model=ConversationResponse,
        summary="대화 조회",
        description=(
            "대화와 답변을 받은 질문을 보낸 순서대로 반환합니다. 답변 근거는 "
            "답변을 만든 시점에 저장한 값이며 다시 계산하지 않습니다."
        ),
        responses=_responses(
            status.HTTP_200_OK,
            AgentErrorCode.AGENT_CONVERSATION_NOT_FOUND,
            CommonErrorCode.INVALID_ARGUMENT,
        ),
    )
    async def get_conversation_route(
        conversation_id: ConversationIdPath,
        response: Response,
        *,
        db_session: SessionDep,
        account: CurrentAccountDep,
    ) -> ConversationResponse:
        with api_errors():
            conversation = await get_conversation.execute(
                db_session,
                account_id=account.account_id,
                conversation_id=conversation_id,
            )
        response.headers["Cache-Control"] = "no-store"
        return mapper.to_conversation_response(conversation)

    @router.delete(
        "/conversations/{conversation_id}",
        operation_id="agentConversationDelete",
        status_code=status.HTTP_204_NO_CONTENT,
        response_class=Response,
        summary="대화 삭제",
        description=(
            "대화와 그 질문·답변을 지웁니다. 삭제한 대화는 목록·조회에 나오지 않고 "
            "이어 물을 수 없습니다. 답변을 만드는 중인 대화는 409를 반환합니다."
        ),
        response_description="대화를 지웠습니다. 본문은 없습니다.",
        responses=_responses(
            status.HTTP_204_NO_CONTENT,
            AgentErrorCode.AGENT_CONVERSATION_NOT_FOUND,
            AgentErrorCode.AGENT_CONVERSATION_BUSY,
            CommonErrorCode.INVALID_ARGUMENT,
        ),
    )
    async def delete_conversation_route(
        conversation_id: ConversationIdPath,
        response: Response,
        *,
        db_session: SessionDep,
        account: CurrentAccountDep,
    ) -> None:
        with api_errors():
            await delete_conversation.execute(
                db_session,
                account_id=account.account_id,
                conversation_id=conversation_id,
            )
        response.headers["Cache-Control"] = "no-store"

    return router

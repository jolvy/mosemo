from collections.abc import AsyncIterable, AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Response, status
from fastapi.sse import EventSourceResponse

from mosemo.agent.application.conversations import (
    DeleteConversation,
    GetConversation,
    ListConversations,
)
from mosemo.agent.application.questions import (
    AskQuestion,
    QuestionEvent,
    StopAnswer,
    StreamQuestion,
)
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
    AnswerTextEvent,
    AnswerTextRollbackEvent,
    ConversationResponse,
    ConversationSummaryResponse,
    EvidenceResponse,
    QuestionAcceptedEvent,
    QuestionCancelledEvent,
    QuestionRequest,
    QuestionResponse,
)
from mosemo.identity.public import AccountNotFoundError
from mosemo.shared.errors import ApiErrorCode, ApiException, CommonErrorCode
from mosemo.shared.openapi import api_error_responses
from mosemo.shared.presentation.current_account import CurrentAccountDep
from mosemo.shared.presentation.schemas import ErrorResponse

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
# The stream's `Cache-Control` also carries FastAPI's `no-cache`.
STREAM_NO_STORE_HEADER = {
    "Cache-Control": {
        "description": "응답을 저장하지 않도록 no-store를 포함해 설정됩니다.",
        "schema": {"type": "string"},
    }
}
# The `data` forms of the streamed question's events; the PRD's table pairs
# each event name with its form.
QuestionStreamData = (
    QuestionAcceptedEvent
    | EvidenceResponse
    | AnswerTextEvent
    | AnswerTextRollbackEvent
    | QuestionResponse
    | QuestionCancelledEvent
    | ErrorResponse
)
ConversationIdPath = Annotated[UUID, Path(description="대화 식별자입니다.")]
QuestionIdPath = Annotated[
    UUID, Path(description="클라이언트가 만든 질문 식별자입니다.")
]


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


def create_question_router(
    *,
    ask_question: AskQuestion,
    stream_question: StreamQuestion,
    stop_answer: StopAnswer,
) -> APIRouter:
    """The question and answer stop routes."""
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

    async def accept_streamed_question(
        body: QuestionRequest,
        response: Response,
        *,
        db_session: SessionDep,
        account: CurrentAccountDep,
    ) -> AsyncIterator[QuestionEvent]:
        """Accepts before the stream opens, so that a refusal is a plain
        error response; the headers set here reach the stream."""
        with api_errors():
            events = await stream_question.execute(
                db_session, mapper.to_entity(body, account_id=account.account_id)
            )
        response.headers["Cache-Control"] = "no-store"
        return events

    @router.post(
        "/questions/stream",
        operation_id="agentQuestionsStream",
        response_class=EventSourceResponse,
        summary="에이전트에게 스트리밍 질문",
        description=(
            "질문을 접수한 뒤 답변이 만들어지는 대로 Server-Sent Events로 보냅니다. "
            "요청 본문과 접수 규칙은 `에이전트에게 질문`과 같고 두 API는 질문 `id`를 "
            "함께 씁니다. 각 이벤트는 `event` 줄에 이름, `data` 줄에 JSON이 옵니다: "
            "`accepted`(`QuestionAcceptedEvent`, 접수 직후 한 번), "
            "`evidence`(답변 근거 항목 하나, 조회가 끝날 때마다), "
            "`text`(`AnswerTextEvent`, 모델이 문장을 내는 대로), "
            "`textRollback`(`AnswerTextRollbackEvent`, 그때까지 받은 `text`를 모두 "
            "버림), `done`(`QuestionResponse`, 답변을 저장한 뒤 한 번), "
            "`cancelled`(`QuestionCancelledEvent`, 문장 없이 답변 중단되어 질문을 "
            "저장하지 않을 때 한 번), `error`(`ErrorResponse`, "
            "`AGENT_ANSWER_UNAVAILABLE`, 답변을 만들지 못했을 때 한 번). 새로 접수된 "
            "질문의 스트림은 `accepted`로 시작해 `done`·`cancelled`·`error` 중 하나로 "
            "끝납니다. 답변이 저장된 질문의 재전송은 모델을 부르지 않고 `done` 하나만 "
            "보냅니다. 접수 전의 거절은 스트림을 열지 않고 오류 응답으로 옵니다. "
            "연결이 끊겨도 답변은 끝까지 만들어 저장하며 끊긴 스트림을 이어 받을 수는 "
            "없습니다. 보낼 이벤트가 없는 동안 연결 유지 주석 줄이 옵니다. 모르는 "
            "이벤트 이름은 건너뜁니다."
        ),
        response_description="질문 하나의 이벤트 스트림입니다.",
        responses={
            status.HTTP_200_OK: {"headers": STREAM_NO_STORE_HEADER},
            **api_error_responses(
                CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN,
                AgentErrorCode.AGENT_USAGE_DENIED,
                AgentErrorCode.AGENT_CONVERSATION_NOT_FOUND,
                AgentErrorCode.AGENT_QUESTION_CONFLICT,
                AgentErrorCode.AGENT_CONVERSATION_BUSY,
                CommonErrorCode.INVALID_ARGUMENT,
                AgentErrorCode.AGENT_ANSWER_UNAVAILABLE,
            ),
        },
    )
    async def stream_question_route(
        events: Annotated[
            AsyncIterator[QuestionEvent], Depends(accept_streamed_question)
        ],
    ) -> AsyncIterable[QuestionStreamData]:
        # Each event is sent with its name; its `data` is one of the forms.
        async for event in events:
            yield mapper.to_server_sent_event(event)

    @router.post(
        "/questions/{question_id}/stop",
        operation_id="agentQuestionStop",
        response_model=QuestionResponse,
        summary="답변 중단",
        description=(
            "답변을 만드는 중인 질문의 답변 만들기를 멈추고, 중단 처리가 끝난 뒤 "
            "응답합니다. 요청 본문은 없습니다. 모델이 낸 문장(조회를 불렀으면 마지막 "
            "조회 뒤의 문장)이 있으면 `stopped`가 true인 답변으로 저장해 200으로 "
            "반환하고, 없으면 질문을 저장하지 않고 204를 반환합니다. 정해진 대기 시간 "
            "안에 중단 처리가 끝나지 않으면 질문을 저장하지 않고 204를 반환합니다. "
            "이미 답변이 저장된 질문은 그 답변을 바꾸지 않고 200으로 반환합니다. 없는 "
            "질문과 다른 계정의 질문은 204입니다. 질문 받기를 끈 설정과 사용량 정책의 "
            "영향을 받지 않습니다. 스트림이 열려 있으면 같은 결과가 `done` 또는 "
            "`cancelled` 이벤트로도 옵니다."
        ),
        response_description="저장된 질문과 답변입니다.",
        responses={
            status.HTTP_200_OK: {"headers": NO_STORE_HEADER},
            status.HTTP_204_NO_CONTENT: {
                "description": "저장된 답변이 없습니다. 본문은 없습니다.",
                "headers": NO_STORE_HEADER,
            },
            **api_error_responses(
                CommonErrorCode.AUTH_INVALID_ACCESS_TOKEN,
                CommonErrorCode.INVALID_ARGUMENT,
            ),
        },
    )
    async def stop_answer_route(
        question_id: QuestionIdPath,
        response: Response,
        *,
        db_session: SessionDep,
        account: CurrentAccountDep,
    ) -> QuestionResponse | Response:
        with api_errors():
            answered = await stop_answer.execute(
                db_session, account_id=account.account_id, question_id=question_id
            )
        if answered is None:
            # Nothing of the question is kept.
            return Response(
                status_code=status.HTTP_204_NO_CONTENT,
                headers={"Cache-Control": "no-store"},
            )
        response.headers["Cache-Control"] = "no-store"
        return mapper.to_question_response(answered)

    return router


def create_conversation_router(
    *,
    list_conversations: ListConversations,
    get_conversation: GetConversation,
    delete_conversation: DeleteConversation,
) -> APIRouter:
    """The conversation list, read and delete routes."""
    router = APIRouter()
    mapper = AgentMapper()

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

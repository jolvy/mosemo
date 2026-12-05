from collections.abc import Mapping

from mosemo.agent.presentation.errors import AgentErrorCode
from mosemo.shared.errors import ApiErrorCode
from mosemo.shared.openapi import ErrorDocs

ERROR_DOCS: Mapping[ApiErrorCode, ErrorDocs] = {
    AgentErrorCode.AGENT_CONVERSATION_NOT_FOUND: ErrorDocs(
        summary="Conversation not found",
        description=(
            "대화가 없거나 삭제되었거나 인증된 계정에 속하지 않습니다. 질문이면 "
            "모델을 호출하지 않습니다."
        ),
    ),
    AgentErrorCode.AGENT_QUESTION_CONFLICT: ErrorDocs(
        summary="Question conflict",
        description="같은 질문 id로 본문이나 conversationId가 다른 질문이 이미 있습니다.",
    ),
    AgentErrorCode.AGENT_CONVERSATION_BUSY: ErrorDocs(
        summary="Conversation busy",
        description=(
            "그 대화에 답변을 만드는 중입니다. 잠시 뒤 같은 질문 id로 다시 보내면 "
            "저장된 답변을 받습니다."
        ),
    ),
    AgentErrorCode.AGENT_USAGE_DENIED: ErrorDocs(
        summary="Usage denied",
        description="사용량 정책이 질문을 거절했습니다. 아무것도 저장하지 않습니다.",
    ),
    AgentErrorCode.AGENT_ANSWER_UNAVAILABLE: ErrorDocs(
        summary="Answer unavailable",
        description=(
            "답변을 만들지 못했거나 질문 받기가 꺼져 있거나 문장 없이 답변 중단되었습니다. "
            "질문은 저장하지 않으며 같은 질문 id로 다시 보낼 수 있습니다. 스트리밍 질문은 질문 받기가 꺼져 "
            "있을 때만 이 응답을 받고, 접수 뒤 답변을 만들지 못하면 같은 본문의 "
            "`error` 이벤트로, 문장 없이 답변 중단되면 `cancelled` 이벤트로 받습니다."
        ),
    ),
}

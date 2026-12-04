from mosemo.shared.errors import ApiErrorCode, ErrorSpec


class AgentErrorCode(ApiErrorCode):
    AGENT_CONVERSATION_NOT_FOUND = ErrorSpec(code=404, message="Conversation not found")
    AGENT_QUESTION_CONFLICT = ErrorSpec(
        code=409, message="Question id is taken by a different question"
    )
    AGENT_CONVERSATION_BUSY = ErrorSpec(
        code=409, message="An answer is being made in the conversation"
    )
    AGENT_USAGE_DENIED = ErrorSpec(code=402, message="Agent usage denied")
    AGENT_ANSWER_UNAVAILABLE = ErrorSpec(code=503, message="Answer unavailable")

from uuid import UUID

from fastapi.sse import ServerSentEvent
from pydantic import TypeAdapter

from mosemo.agent.application.questions import (
    AnswerCancelled,
    AnswerFailed,
    AnswerSaved,
    QuestionAccepted,
    QuestionEvent,
)
from mosemo.agent.domain.answers import EvidenceFound, TextPiece, TextRollback
from mosemo.agent.domain.conversations import (
    Conversation,
    ConversationSummary,
    NewQuestion,
    Question,
)
from mosemo.agent.domain.evidence import evidence_to_json
from mosemo.agent.presentation.errors import AgentErrorCode
from mosemo.agent.presentation.schemas import (
    AnswerResponse,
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
from mosemo.shared.presentation.schemas import ErrorPayload, ErrorResponse

# The stored evidence is already in its public JSON form.
_EVIDENCE = TypeAdapter(list[EvidenceResponse])
_ONE_EVIDENCE = TypeAdapter(EvidenceResponse)
_UNAVAILABLE = AgentErrorCode.AGENT_ANSWER_UNAVAILABLE


class AgentMapper:
    def to_entity(self, request: QuestionRequest, *, account_id: UUID) -> NewQuestion:
        return NewQuestion(
            account_id=account_id,
            id=request.id,
            conversation_id=request.conversation_id,
            text=request.text,
        )

    def to_question_response(self, question: Question) -> QuestionResponse:
        """An answered question with its stored answer, as it was made."""
        answer = question.answer()
        return QuestionResponse(
            id=question.id,
            conversation_id=question.conversation_id,
            text=question.text,
            asked_at=question.accepted_at,
            answer=AnswerResponse(
                text=answer.text,
                stopped=answer.stopped,
                insufficient_evidence=answer.insufficient_evidence,
                evidence=_EVIDENCE.validate_python(answer.evidence),
            ),
        )

    def to_summary_response(
        self, summary: ConversationSummary
    ) -> ConversationSummaryResponse:
        return ConversationSummaryResponse(
            id=summary.id,
            title=summary.title,
            created_at=summary.created_at,
            last_asked_at=summary.last_asked_at,
        )

    def to_conversation_response(
        self, conversation: Conversation
    ) -> ConversationResponse:
        return ConversationResponse(
            id=conversation.id,
            title=conversation.title,
            created_at=conversation.created_at,
            questions=[
                self.to_question_response(question)
                for question in conversation.answered_questions()
            ],
        )

    def to_server_sent_event(self, event: QuestionEvent) -> ServerSentEvent:
        """A streamed question's event: its name and its `data` form."""
        match event:
            case QuestionAccepted(question=question):
                return ServerSentEvent(
                    event="accepted",
                    data=QuestionAcceptedEvent(
                        id=question.id,
                        conversation_id=question.conversation_id,
                        asked_at=question.accepted_at,
                    ),
                )
            case EvidenceFound(evidence=evidence):
                return ServerSentEvent(
                    event="evidence",
                    data=_ONE_EVIDENCE.validate_python(evidence_to_json(evidence)),
                )
            case TextPiece(text=text):
                return ServerSentEvent(event="text", data=AnswerTextEvent(delta=text))
            case TextRollback():
                return ServerSentEvent(
                    event="textRollback", data=AnswerTextRollbackEvent()
                )
            case AnswerSaved(question=question):
                return ServerSentEvent(
                    event="done", data=self.to_question_response(question)
                )
            case AnswerCancelled(question_id=question_id):
                return ServerSentEvent(
                    event="cancelled", data=QuestionCancelledEvent(id=question_id)
                )
            case AnswerFailed():
                return ServerSentEvent(
                    event="error",
                    data=ErrorResponse(
                        error=ErrorPayload(
                            status=_UNAVAILABLE.status,
                            code=_UNAVAILABLE.code,
                            message=_UNAVAILABLE.message,
                            details=[],
                        )
                    ),
                )

from uuid import UUID

from pydantic import TypeAdapter

from mosemo.agent.domain.conversations import (
    Conversation,
    ConversationSummary,
    NewQuestion,
    Question,
)
from mosemo.agent.presentation.schemas import (
    AnswerResponse,
    ConversationResponse,
    ConversationSummaryResponse,
    EvidenceResponse,
    QuestionRequest,
    QuestionResponse,
)

# The stored evidence is already in its public JSON form.
_EVIDENCE = TypeAdapter(list[EvidenceResponse])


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

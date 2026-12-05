from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid7

from mosemo.shared.domain.aggregates import AggregateRoot

# The answer evidence in its public API form, one object per query in the
# order the queries ran.
type Evidence = list[dict[str, object]]


class ConversationBusyError(Exception):
    """The conversation already has a question whose answer is being made."""


class QuestionConflictError(Exception):
    """The question identifier is taken by a different question."""


class AnswerDiscardedError(Exception):
    """The answer arrived without its acceptance, or after it expired."""


class QuestionStatus(StrEnum):
    PENDING = "pending"
    ANSWERED = "answered"


@dataclass(frozen=True, slots=True, kw_only=True)
class Answer:
    """The text and evidence made for one question."""

    text: str
    # True when answer making was stopped and the text is what was made by then.
    stopped: bool
    insufficient_evidence: bool
    evidence: Evidence
    answered_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class NewQuestion:
    """A question as the account sends it; `conversation_id` None starts a
    conversation."""

    account_id: UUID
    id: UUID
    conversation_id: UUID | None
    text: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ConversationSummary:
    """A listed conversation: one with an answered question."""

    id: UUID
    title: str
    created_at: datetime
    last_asked_at: datetime


@dataclass(eq=False, repr=False, kw_only=True)
class Question:
    """A question of a conversation; pending until its answer is attached."""

    account_id: UUID
    id: UUID
    conversation_id: UUID
    # The conversation's latest answered question when this one was accepted.
    previous_question_id: UUID | None
    text: str
    accepted_at: datetime
    status: QuestionStatus = QuestionStatus.PENDING
    answer_text: str | None = None
    insufficient_evidence: bool | None = None
    evidence: Evidence | None = None
    answered_at: datetime | None = None
    stopped: bool | None = None
    # When a stop was first requested; only a pending question has one.
    stop_requested_at: datetime | None = None

    def is_pending(self) -> bool:
        return self.status == QuestionStatus.PENDING

    def is_expired(self, *, now: datetime, expiry: timedelta) -> bool:
        """Whether this pending acceptance has run out."""
        return self.is_pending() and now >= self.accepted_at + expiry

    def is_resent_as(self, *, text: str, conversation_id: UUID | None) -> bool:
        """Whether a resend with this text and conversation is this question.

        A question first sent without a conversation is resent without one, so
        a null conversation matches only the conversation's first question.
        """
        if text != self.text:
            return False
        if conversation_id is None:
            return self.previous_question_id is None
        return conversation_id == self.conversation_id

    def answer(self) -> Answer:
        if (
            self.answer_text is None
            or self.stopped is None
            or self.insufficient_evidence is None
            or self.evidence is None
            or self.answered_at is None
        ):
            raise ValueError("the question has no answer")
        return Answer(
            text=self.answer_text,
            stopped=self.stopped,
            insufficient_evidence=self.insufficient_evidence,
            evidence=self.evidence,
            answered_at=self.answered_at,
        )

    def record_answer(self, answer: Answer) -> None:
        self.status = QuestionStatus.ANSWERED
        self.answer_text = answer.text
        self.stopped = answer.stopped
        self.stop_requested_at = None
        self.insufficient_evidence = answer.insufficient_evidence
        self.evidence = answer.evidence
        self.answered_at = answer.answered_at


@dataclass(eq=False, repr=False, kw_only=True)
class Conversation(AggregateRoot):
    """An account's questions and answers in the order they were accepted.

    It holds at most one pending question. A conversation without an answered
    question has no `last_asked_at` and is neither listed nor shown.
    """

    account_id: UUID
    title: str
    created_at: datetime
    last_asked_at: datetime | None = None
    questions: list[Question] = field(default_factory=list)
    id: UUID = field(default_factory=uuid7)

    def is_empty(self) -> bool:
        return not self.questions

    def is_shown(self) -> bool:
        """Whether the account sees it: listed, shown and deletable."""
        return self.last_asked_at is not None

    def check_deletable(self, *, now: datetime, expiry: timedelta) -> None:
        """Raises `ConversationBusyError` while an acceptance is unexpired; an
        expired one goes with the conversation."""
        for question in self._pending():
            if not question.is_expired(now=now, expiry=expiry):
                raise ConversationBusyError

    def answered_questions(self) -> list[Question]:
        """The answered questions in the order they were accepted."""
        return [question for question in self.questions if not question.is_pending()]

    def accept(
        self,
        *,
        question_id: UUID,
        text: str,
        accepted_at: datetime,
        expiry: timedelta,
    ) -> Question:
        """Add a pending question after dropping an expired acceptance.

        Raises `ConversationBusyError` while an acceptance is unexpired.
        """
        for question in self._pending():
            if not question.is_expired(now=accepted_at, expiry=expiry):
                raise ConversationBusyError
            self.questions.remove(question)
        answered = [q for q in self.questions if not q.is_pending()]
        question = Question(
            account_id=self.account_id,
            id=question_id,
            conversation_id=self.id,
            previous_question_id=answered[-1].id if answered else None,
            text=text,
            accepted_at=accepted_at,
        )
        self.questions.append(question)
        return question

    def resend(
        self,
        *,
        question_id: UUID,
        text: str,
        conversation_id: UUID | None,
        now: datetime,
        expiry: timedelta,
    ) -> Question | None:
        """Decide a question sent again with an identifier this conversation has.

        Returns the answered question when it was already answered, or None
        after dropping its expired acceptance; the caller then deletes the
        conversation if it is empty and accepts the question anew.
        Raises `QuestionConflictError` when the answered question differs and
        `ConversationBusyError` while its acceptance is unexpired.
        """
        stored = self._question(question_id)
        if not stored.is_pending():
            if not stored.is_resent_as(text=text, conversation_id=conversation_id):
                raise QuestionConflictError
            return stored
        if not stored.is_expired(now=now, expiry=expiry):
            raise ConversationBusyError
        self.questions.remove(stored)
        return None

    def request_stop(
        self, *, question_id: UUID, now: datetime, expiry: timedelta
    ) -> Question | None:
        """Take a stop request for a question this conversation has.

        Returns the answered question unchanged, or the pending question marked
        as stop requested (keeping the first request's time), or None after
        dropping its expired acceptance; the caller then deletes the
        conversation if it is empty.
        """
        stored = self._question(question_id)
        if not stored.is_pending():
            return stored
        if stored.is_expired(now=now, expiry=expiry):
            self.questions.remove(stored)
            return None
        if stored.stop_requested_at is None:
            stored.stop_requested_at = now
        return stored

    def drop_unfinished_stop(self, *, question_id: UUID, accepted_at: datetime) -> bool:
        """Remove the acceptance accepted at `accepted_at` when a stop was
        requested and its answer making did not end within the wait.

        Returns whether it was removed; other rows are left alone.
        """
        own = self._own_acceptance(question_id, accepted_at=accepted_at)
        if own is None or own.stop_requested_at is None:
            return False
        self.questions.remove(own)
        return True

    def attach_answer(
        self,
        *,
        question_id: UUID,
        accepted_at: datetime,
        answer: Answer,
        expiry: timedelta,
    ) -> Question:
        """Answer the caller's own acceptance, the pending question accepted at
        `accepted_at`; other rows are left alone.

        Raises `AnswerDiscardedError` without an own acceptance, and after
        removing it when it expired by the time the answer was made.
        """
        own = self._own_acceptance(question_id, accepted_at=accepted_at)
        if own is None:
            raise AnswerDiscardedError
        if own.is_expired(now=answer.answered_at, expiry=expiry):
            self.questions.remove(own)
            raise AnswerDiscardedError
        own.record_answer(answer)
        self.last_asked_at = own.accepted_at
        return own

    def cancel(self, *, question_id: UUID, accepted_at: datetime) -> bool:
        """Remove the caller's own acceptance if it is still there; return
        whether it was."""
        own = self._own_acceptance(question_id, accepted_at=accepted_at)
        if own is None:
            return False
        self.questions.remove(own)
        return True

    def answered_question(
        self, question_id: UUID, *, accepted_at: datetime
    ) -> Question | None:
        """The question accepted at `accepted_at` once it is answered; the
        same identifier accepted anew after an expiry is another question."""
        for question in self.answered_questions():
            if question.id == question_id and question.accepted_at == accepted_at:
                return question
        return None

    def _pending(self) -> list[Question]:
        return [question for question in self.questions if question.is_pending()]

    def _question(self, question_id: UUID) -> Question:
        for question in self.questions:
            if question.id == question_id:
                return question
        raise ValueError("the conversation has no such question")

    def _own_acceptance(
        self, question_id: UUID, *, accepted_at: datetime
    ) -> Question | None:
        for question in self._pending():
            if question.id == question_id and question.accepted_at == accepted_at:
                return question
        return None

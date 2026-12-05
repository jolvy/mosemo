"""The conversation decides acceptance, resends and answers itself (#427)."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from mosemo.agent.domain.conversations import (
    Answer,
    AnswerDiscardedError,
    Conversation,
    ConversationBusyError,
    Question,
    QuestionConflictError,
    QuestionStatus,
)

START = datetime(2026, 11, 1, tzinfo=UTC)
EXPIRY = timedelta(seconds=90)
TEXT = "이번 주에 언제 집중이 깨졌어?"


def new_conversation() -> Conversation:
    return Conversation(account_id=uuid4(), title=TEXT, created_at=START)


def answer_at(answered_at: datetime, *, stopped: bool = False) -> Answer:
    return Answer(
        text="오후에 이탈이 많았습니다.",
        stopped=stopped,
        insufficient_evidence=False,
        evidence=[{"kind": "targetTransitions", "count": 3, "shortDwellCount": 1}],
        answered_at=answered_at,
    )


def accept(
    conversation: Conversation, accepted_at: datetime, *, text: str = TEXT
) -> Question:
    return conversation.accept(
        question_id=uuid4(), text=text, accepted_at=accepted_at, expiry=EXPIRY
    )


def accept_and_answer(conversation: Conversation, accepted_at: datetime) -> Question:
    question = accept(conversation, accepted_at)
    return conversation.attach_answer(
        question_id=question.id,
        accepted_at=accepted_at,
        answer=answer_at(accepted_at + timedelta(seconds=5)),
        expiry=EXPIRY,
    )


def resend(
    conversation: Conversation,
    question_id: UUID,
    *,
    text: str = TEXT,
    conversation_id: UUID | None,
    now: datetime = START,
) -> Question | None:
    return conversation.resend(
        question_id=question_id,
        text=text,
        conversation_id=conversation_id,
        now=now,
        expiry=EXPIRY,
    )


class TestAccept:
    def test_a_new_conversation_accepts_a_first_question_without_a_previous_one(
        self,
    ) -> None:
        conversation = new_conversation()

        question = accept(conversation, START)

        assert conversation.questions == [question]
        assert question.status is QuestionStatus.PENDING
        assert question.previous_question_id is None
        assert question.conversation_id == conversation.id
        assert question.account_id == conversation.account_id
        assert conversation.last_asked_at is None

    def test_an_unexpired_pending_question_makes_the_conversation_busy(
        self,
    ) -> None:
        conversation = new_conversation()
        pending = accept(conversation, START)

        with pytest.raises(ConversationBusyError):
            accept(conversation, START + EXPIRY - timedelta(microseconds=1))

        assert conversation.questions == [pending]

    def test_an_expired_pending_question_is_dropped_for_the_new_one(self) -> None:
        conversation = new_conversation()
        accept(conversation, START)

        question = accept(conversation, START + EXPIRY)

        assert conversation.questions == [question]
        assert question.previous_question_id is None

    def test_the_previous_question_is_the_latest_answered_one(self) -> None:
        conversation = new_conversation()
        accept_and_answer(conversation, START)
        latest = accept_and_answer(conversation, START + timedelta(minutes=1))
        accept(conversation, START + timedelta(minutes=2))

        question = accept(conversation, START + timedelta(minutes=2) + EXPIRY)

        assert question.previous_question_id == latest.id


class TestResend:
    def test_the_same_text_and_conversation_get_the_stored_answer(self) -> None:
        conversation = new_conversation()
        accept_and_answer(conversation, START)
        stored = accept_and_answer(conversation, START + timedelta(minutes=1))

        again = resend(conversation, stored.id, conversation_id=conversation.id)

        assert again is stored
        assert again.answer() == answer_at(START + timedelta(minutes=1, seconds=5))

    def test_a_different_text_conflicts(self) -> None:
        conversation = new_conversation()
        stored = accept_and_answer(conversation, START)

        with pytest.raises(QuestionConflictError):
            resend(conversation, stored.id, text="다른 질문", conversation_id=None)

    def test_a_different_conversation_conflicts(self) -> None:
        conversation = new_conversation()
        stored = accept_and_answer(conversation, START)

        with pytest.raises(QuestionConflictError):
            resend(conversation, stored.id, conversation_id=uuid4())

    def test_no_conversation_gets_the_first_questions_answer(self) -> None:
        conversation = new_conversation()
        first = accept_and_answer(conversation, START)

        assert resend(conversation, first.id, conversation_id=None) is first

    def test_no_conversation_conflicts_for_a_later_question(self) -> None:
        conversation = new_conversation()
        accept_and_answer(conversation, START)
        later = accept_and_answer(conversation, START + timedelta(minutes=1))

        with pytest.raises(QuestionConflictError):
            resend(conversation, later.id, conversation_id=None)

    def test_an_unexpired_pending_question_makes_the_conversation_busy(
        self,
    ) -> None:
        conversation = new_conversation()
        pending = accept(conversation, START)

        with pytest.raises(ConversationBusyError):
            resend(
                conversation,
                pending.id,
                conversation_id=None,
                now=START + EXPIRY - timedelta(microseconds=1),
            )

        assert conversation.questions == [pending]

    def test_an_expired_pending_question_is_dropped_to_accept_again(self) -> None:
        conversation = new_conversation()
        answered = accept_and_answer(conversation, START)
        pending = accept(conversation, START + timedelta(minutes=1))

        dropped = resend(
            conversation,
            pending.id,
            conversation_id=conversation.id,
            now=pending.accepted_at + EXPIRY,
        )

        assert dropped is None
        assert conversation.questions == [answered]
        assert not conversation.is_empty()

    def test_dropping_the_only_question_leaves_the_conversation_empty(self) -> None:
        conversation = new_conversation()
        pending = accept(conversation, START)

        resend(conversation, pending.id, conversation_id=None, now=START + EXPIRY)

        assert conversation.is_empty()


class TestAttachAnswer:
    def test_the_own_acceptance_is_answered_and_marks_the_last_asked_time(
        self,
    ) -> None:
        conversation = new_conversation()
        question = accept(conversation, START)
        answer = answer_at(START + EXPIRY - timedelta(microseconds=1))

        answered = conversation.attach_answer(
            question_id=question.id,
            accepted_at=START,
            answer=answer,
            expiry=EXPIRY,
        )

        assert answered is question
        assert question.status is QuestionStatus.ANSWERED
        assert question.answer() == answer
        assert conversation.last_asked_at == START

    @pytest.mark.parametrize("stopped", [True, False])
    def test_an_answer_clears_the_stop_request(self, *, stopped: bool) -> None:
        conversation = new_conversation()
        question = accept(conversation, START)
        conversation.request_stop(question_id=question.id, now=START, expiry=EXPIRY)
        answer = answer_at(START + timedelta(seconds=5), stopped=stopped)

        conversation.attach_answer(
            question_id=question.id, accepted_at=START, answer=answer, expiry=EXPIRY
        )

        assert question.stopped is stopped
        assert question.stop_requested_at is None
        assert question.answer() == answer

    def test_a_pending_question_accepted_at_another_time_is_left_alone(
        self,
    ) -> None:
        conversation = new_conversation()
        # The first attempt expired and the same question was accepted again.
        again = conversation.accept(
            question_id=uuid4(),
            text=TEXT,
            accepted_at=START + EXPIRY,
            expiry=EXPIRY,
        )

        with pytest.raises(AnswerDiscardedError):
            conversation.attach_answer(
                question_id=again.id,
                accepted_at=START,
                answer=answer_at(START + EXPIRY + timedelta(seconds=1)),
                expiry=EXPIRY,
            )

        assert conversation.questions == [again]
        assert again.status is QuestionStatus.PENDING
        assert again.accepted_at == START + EXPIRY
        assert conversation.last_asked_at is None

    def test_an_expired_own_acceptance_is_dropped_and_the_answer_discarded(
        self,
    ) -> None:
        conversation = new_conversation()
        question = accept(conversation, START)

        with pytest.raises(AnswerDiscardedError):
            conversation.attach_answer(
                question_id=question.id,
                accepted_at=START,
                answer=answer_at(START + EXPIRY),
                expiry=EXPIRY,
            )

        assert conversation.is_empty()
        assert conversation.last_asked_at is None

    def test_an_answered_question_is_not_answered_again(self) -> None:
        conversation = new_conversation()
        answered = accept_and_answer(conversation, START)

        with pytest.raises(AnswerDiscardedError):
            conversation.attach_answer(
                question_id=answered.id,
                accepted_at=START,
                answer=answer_at(START + timedelta(seconds=9)),
                expiry=EXPIRY,
            )


class TestRequestStop:
    def test_an_answered_question_is_returned_unchanged(self) -> None:
        conversation = new_conversation()
        answered = accept_and_answer(conversation, START)
        before = answered.answer()

        stopped = conversation.request_stop(
            question_id=answered.id, now=START + timedelta(minutes=1), expiry=EXPIRY
        )

        assert stopped is answered
        assert answered.answer() == before
        assert answered.stop_requested_at is None
        assert conversation.questions == [answered]

    def test_a_pending_question_keeps_the_first_request_time(self) -> None:
        conversation = new_conversation()
        pending = accept(conversation, START)
        first = START + timedelta(seconds=10)

        marked = conversation.request_stop(
            question_id=pending.id, now=first, expiry=EXPIRY
        )
        again = conversation.request_stop(
            question_id=pending.id, now=first + timedelta(seconds=5), expiry=EXPIRY
        )

        assert marked is pending
        assert again is pending
        assert pending.is_pending()
        assert pending.stop_requested_at == first
        assert conversation.questions == [pending]

    def test_an_expired_acceptance_is_dropped(self) -> None:
        conversation = new_conversation()
        answered = accept_and_answer(conversation, START)
        pending = accept(conversation, START + timedelta(minutes=1))

        dropped = conversation.request_stop(
            question_id=pending.id, now=pending.accepted_at + EXPIRY, expiry=EXPIRY
        )

        assert dropped is None
        assert conversation.questions == [answered]


class TestDropUnfinishedStop:
    def test_the_stop_requested_acceptance_is_removed(self) -> None:
        conversation = new_conversation()
        answered = accept_and_answer(conversation, START)
        pending = accept(conversation, START + timedelta(minutes=1))
        conversation.request_stop(
            question_id=pending.id, now=pending.accepted_at, expiry=EXPIRY
        )

        dropped = conversation.drop_unfinished_stop(
            question_id=pending.id, accepted_at=pending.accepted_at
        )

        assert dropped
        assert conversation.questions == [answered]

    def test_a_pending_question_without_a_stop_request_is_kept(self) -> None:
        conversation = new_conversation()
        pending = accept(conversation, START)

        dropped = conversation.drop_unfinished_stop(
            question_id=pending.id, accepted_at=START
        )

        assert not dropped
        assert conversation.questions == [pending]

    def test_an_acceptance_at_another_time_is_kept(self) -> None:
        conversation = new_conversation()
        # The stopped acceptance expired and the same question was accepted again.
        again = accept(conversation, START + EXPIRY)
        conversation.request_stop(
            question_id=again.id, now=START + EXPIRY, expiry=EXPIRY
        )

        dropped = conversation.drop_unfinished_stop(
            question_id=again.id, accepted_at=START
        )

        assert not dropped
        assert conversation.questions == [again]
        assert again.stop_requested_at == START + EXPIRY

    def test_an_answered_question_is_kept(self) -> None:
        conversation = new_conversation()
        answered = accept_and_answer(conversation, START)

        dropped = conversation.drop_unfinished_stop(
            question_id=answered.id, accepted_at=START
        )

        assert not dropped
        assert conversation.questions == [answered]


class TestCancel:
    def test_the_own_acceptance_is_removed(self) -> None:
        conversation = new_conversation()
        answered = accept_and_answer(conversation, START)
        pending = accept(conversation, START + timedelta(minutes=1))

        removed = conversation.cancel(
            question_id=pending.id, accepted_at=pending.accepted_at
        )

        assert removed
        assert conversation.questions == [answered]

    def test_without_an_own_acceptance_nothing_changes(self) -> None:
        conversation = new_conversation()
        pending = accept(conversation, START)

        removed = conversation.cancel(
            question_id=pending.id, accepted_at=START - EXPIRY
        )

        assert not removed
        assert conversation.questions == [pending]


def test_only_an_answered_question_is_given_by_its_acceptance() -> None:
    conversation = new_conversation()
    answered = accept_and_answer(conversation, START)
    pending = accept(conversation, START + timedelta(minutes=1))

    assert conversation.answered_question(answered.id, accepted_at=START) is answered
    assert (
        conversation.answered_question(answered.id, accepted_at=START - EXPIRY) is None
    )
    assert (
        conversation.answered_question(pending.id, accepted_at=pending.accepted_at)
        is None
    )
    assert conversation.answered_question(uuid4(), accepted_at=START) is None


def test_a_question_without_an_answer_has_none_to_give() -> None:
    question = accept(new_conversation(), START)

    with pytest.raises(ValueError, match="no answer"):
        question.answer()


def test_a_resend_of_an_unknown_question_is_a_caller_error() -> None:
    with pytest.raises(ValueError, match="no such question"):
        resend(new_conversation(), uuid4(), conversation_id=None)


def test_answered_questions_leave_out_the_pending_one() -> None:
    conversation = new_conversation()
    first = accept_and_answer(conversation, START)
    second = accept_and_answer(conversation, START + timedelta(minutes=1))
    accept(conversation, START + timedelta(minutes=2))

    assert conversation.answered_questions() == [first, second]


def test_a_conversation_is_shown_once_a_question_is_answered() -> None:
    conversation = new_conversation()
    accept(conversation, START)
    assert not conversation.is_shown()

    conversation.questions.clear()
    accept_and_answer(conversation, START)

    assert conversation.is_shown()


def test_a_conversation_making_an_answer_cannot_be_deleted() -> None:
    """AC-9103: until the acceptance expires."""
    conversation = new_conversation()
    accept_and_answer(conversation, START)
    accept(conversation, START + timedelta(minutes=1))

    with pytest.raises(ConversationBusyError):
        conversation.check_deletable(
            now=START + timedelta(minutes=1) + EXPIRY - timedelta(seconds=1),
            expiry=EXPIRY,
        )
    conversation.check_deletable(
        now=START + timedelta(minutes=1) + EXPIRY, expiry=EXPIRY
    )


def test_a_conversation_without_a_pending_question_can_be_deleted() -> None:
    conversation = new_conversation()
    accept_and_answer(conversation, START)

    conversation.check_deletable(now=START, expiry=EXPIRY)

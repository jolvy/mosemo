"""질문하기: one question in three parts on the request's DB session.

1. Acceptance (one `unit_of_work`): the pending question is written and
   committed, or the stored answer of a resend is returned.
2. Answer making (no transaction): the prior turns are read in one
   `read_snapshot`, then the answer model runs under the answer time limit
   and calls the activity queries, each in its own snapshot.
3. Finish (one `unit_of_work`): the conversation attaches the answer or drops
   the acceptance, and the answer record is written.

Nothing here logs question, answer or title text.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from time import perf_counter
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.application.activity_lookup import ActivityLookups
from mosemo.agent.application.ports import AnswerModel
from mosemo.agent.application.usage import UsagePolicy
from mosemo.agent.domain.activity_queries import (
    QueryArgumentRejectedError,
    QueryLimitExceededError,
)
from mosemo.agent.domain.answer_records import AnswerOutcome, AnswerRecord
from mosemo.agent.domain.answers import (
    ActivityQueryRunners,
    AnswerAttempt,
    AnswerDraft,
    AnswerModelError,
    AnswerModelFailure,
    AnswerRequest,
    AnswerUnavailableError,
    AnswerUsage,
    ConversationNotFoundError,
    LabelName,
    PriorTurn,
    QuestionSettings,
    TextPiece,
    TextRollback,
    UsageDeniedError,
)
from mosemo.agent.domain.conversations import (
    Answer,
    AnswerDiscardedError,
    Conversation,
    ConversationBusyError,
    NewQuestion,
    Question,
)
from mosemo.agent.domain.evidence import (
    answer_is_insufficient,
    evidence_from_json,
    evidence_to_json,
)
from mosemo.agent.infrastructure.answer_records import AnswerRecordRepository
from mosemo.agent.infrastructure.conversations import ConversationRepository
from mosemo.identity.public import AccountDirectory, AccountNotFoundError
from mosemo.labels.public import LabelCatalog
from mosemo.platform.database.transactions import (
    read_snapshot,
    reset_session,
    unit_of_work,
)
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.application.use_case import UseCase

logger = logging.getLogger(__name__)
OPERATION = "agent_answer"


class QuestionAttempts:
    """Accepts questions and finishes their answers inside the use case's
    write transactions, holding the conversation row lock."""

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        conversations: ConversationRepository,
        records: AnswerRecordRepository,
        usage: UsagePolicy,
        settings: QuestionSettings,
    ) -> None:
        self._accounts = accounts
        self._conversations = conversations
        self._records = records
        self._usage = usage
        self._settings = settings

    async def accept(
        self, db_session: AsyncSession, question: NewQuestion, *, now: datetime
    ) -> Question:
        """The pending question just accepted, or the answered question a
        resend asks for again.

        Raises identity's `AccountNotFoundError` for a deleted account,
        `AnswerUnavailableError` when questions are switched off,
        `UsageDeniedError`, `ConversationNotFoundError`, and the conversation's
        `ConversationBusyError` and `QuestionConflictError`.
        """
        await self._accounts.ensure_active(db_session, question.account_id)
        if not self._settings.questions_enabled:
            raise AnswerUnavailableError
        if not await self._usage.allows(db_session, question.account_id):
            raise UsageDeniedError
        expiry = self._settings.acceptance_expiry
        sent_before = await self._conversations.find_locked_by_question(
            db_session, account_id=question.account_id, question_id=question.id
        )
        if sent_before is not None:
            answered = sent_before.resend(
                question_id=question.id,
                text=question.text,
                conversation_id=question.conversation_id,
                now=now,
                expiry=expiry,
            )
            if answered is not None:
                return answered
            await self._save_or_delete(db_session, sent_before)
        conversation = await self._conversation_for(db_session, question, now=now)
        pending = conversation.accept(
            question_id=question.id, text=question.text, accepted_at=now, expiry=expiry
        )
        if not await self._conversations.add_pending(db_session, conversation):
            raise ConversationBusyError
        return pending

    async def finish(
        self,
        db_session: AsyncSession,
        *,
        pending: Question,
        attempt: AnswerAttempt,
        duration_ms: int,
        now: datetime,
    ) -> tuple[AnswerOutcome, Question | None]:
        """Attach the answer to the caller's own acceptance or drop it, and
        write the answer record; return the outcome and the answered question."""
        conversation = await self._conversations.find_locked(
            db_session,
            account_id=pending.account_id,
            conversation_id=pending.conversation_id,
        )
        outcome, answered = self._close(
            conversation, pending=pending, attempt=attempt, now=now
        )
        if conversation is not None:
            await self._save_or_delete(db_session, conversation)
        draft = attempt.result
        if isinstance(draft, AnswerDraft):
            if answered is not None:
                await self._usage.record_usage(
                    db_session,
                    AnswerUsage(
                        account_id=pending.account_id,
                        model=draft.model,
                        input_tokens=draft.input_tokens,
                        output_tokens=draft.output_tokens,
                        cache_read_tokens=draft.cache_read_tokens,
                    ),
                )
            record = AnswerRecord(
                account_id=pending.account_id,
                created_at=now,
                outcome=outcome,
                duration_ms=duration_ms,
                tool_calls=attempt.query_count,
                model=draft.model,
                prompt_version=draft.prompt_version,
                input_tokens=draft.input_tokens,
                output_tokens=draft.output_tokens,
                cache_read_tokens=draft.cache_read_tokens,
            )
        else:
            record = AnswerRecord(
                account_id=pending.account_id,
                created_at=now,
                outcome=outcome,
                duration_ms=duration_ms,
                tool_calls=attempt.query_count,
            )
        await self._records.add(db_session, record)
        return outcome, answered

    def _close(
        self,
        conversation: Conversation | None,
        *,
        pending: Question,
        attempt: AnswerAttempt,
        now: datetime,
    ) -> tuple[AnswerOutcome, Question | None]:
        draft = attempt.result
        if not isinstance(draft, AnswerDraft):
            if conversation is not None:
                conversation.cancel(
                    question_id=pending.id, accepted_at=pending.accepted_at
                )
            return draft, None
        if conversation is None:
            return AnswerOutcome.EXPIRED, None
        try:
            answered = conversation.attach_answer(
                question_id=pending.id,
                accepted_at=pending.accepted_at,
                answer=Answer(
                    text=draft.text,
                    stopped=False,
                    insufficient_evidence=answer_is_insufficient(attempt.evidence),
                    evidence=[evidence_to_json(item) for item in attempt.evidence],
                    answered_at=now,
                ),
                expiry=self._settings.acceptance_expiry,
            )
        except AnswerDiscardedError:
            return AnswerOutcome.EXPIRED, None
        return AnswerOutcome.ANSWERED, answered

    async def _conversation_for(
        self, db_session: AsyncSession, question: NewQuestion, *, now: datetime
    ) -> Conversation:
        """The account's conversation, locked, or a new one titled with the
        question text."""
        if question.conversation_id is None:
            return Conversation(
                account_id=question.account_id, title=question.text, created_at=now
            )
        conversation = await self._conversations.find_locked(
            db_session,
            account_id=question.account_id,
            conversation_id=question.conversation_id,
        )
        if conversation is None:
            raise ConversationNotFoundError
        return conversation

    async def _save_or_delete(
        self, db_session: AsyncSession, conversation: Conversation
    ) -> None:
        """A conversation left without questions is deleted."""
        if conversation.is_empty():
            await self._conversations.delete(db_session, conversation)
        else:
            await self._conversations.save(db_session, conversation)


class AnswerRequests:
    """Builds the model's answer request inside the caller's read snapshot."""

    def __init__(
        self,
        *,
        conversations: ConversationRepository,
        accounts: AccountDirectory,
        labels: LabelCatalog,
        clock: Clock,
    ) -> None:
        self._conversations = conversations
        self._accounts = accounts
        self._labels = labels
        self._clock = clock

    async def build(self, db_session: AsyncSession, pending: Question) -> AnswerRequest:
        account_id = pending.account_id
        timezone = await self._accounts.get_timezone(db_session, account_id)
        labels = await self._labels.list_active(db_session, account_id)
        conversation = await self._conversations.find(
            db_session, account_id=account_id, conversation_id=pending.conversation_id
        )
        answered = conversation.answered_questions() if conversation else []
        return AnswerRequest(
            prior_turns=tuple(_prior_turn(question) for question in answered),
            today=self._clock().astimezone(ZoneInfo(timezone.value)).date(),
            timezone=timezone.value,
            labels=tuple(
                LabelName(id=label.id, display_name=label.display_name)
                for label in labels
            ),
            question=pending.text,
        )


def _prior_turn(question: Question) -> PriorTurn:
    answer = question.answer()
    return PriorTurn(
        question=question.text,
        answer=answer.text,
        evidence=tuple(evidence_from_json(item) for item in answer.evidence),
    )


class _QueryWatch:
    """Notes how a query call failed, whatever the model then makes of it.

    A rejected argument is not a failure: the model may call again.
    """

    def __init__(self) -> None:
        self.outcome: AnswerOutcome | None = None

    def watch[A, R](
        self, runner: Callable[[A], Awaitable[R]]
    ) -> Callable[[A], Awaitable[R]]:
        async def run(arguments: A) -> R:
            try:
                return await runner(arguments)
            except QueryArgumentRejectedError:
                raise
            except QueryLimitExceededError:
                self.outcome = self.outcome or AnswerOutcome.TOOL_LIMIT
                raise
            except Exception:
                self.outcome = self.outcome or AnswerOutcome.QUERY_ERROR
                raise

        return run


def _failure(
    error: Exception, *, timed_out: bool, query_outcome: AnswerOutcome | None
) -> AnswerOutcome:
    if timed_out:
        return AnswerOutcome.TIMEOUT
    if query_outcome is not None:
        return query_outcome
    if (
        isinstance(error, AnswerModelError)
        and error.failure is AnswerModelFailure.REQUEST_LIMIT
    ):
        return AnswerOutcome.TOOL_LIMIT
    return AnswerOutcome.MODEL_ERROR


def _ignore_text(note: TextPiece | TextRollback) -> None:
    pass


class AnswerWriter:
    """Runs the answer model under the answer time limit with the question's
    activity queries, outside any transaction."""

    def __init__(
        self,
        *,
        lookups: ActivityLookups,
        model: AnswerModel,
        settings: QuestionSettings,
    ) -> None:
        self._lookups = lookups
        self._model = model
        self._settings = settings

    async def write(
        self, db_session: AsyncSession, request: AnswerRequest, *, account_id: UUID
    ) -> AnswerAttempt:
        lookup = self._lookups.start(db_session, account_id)
        watch = _QueryWatch()
        deadline = asyncio.timeout(self._settings.answer_timeout.total_seconds())
        result: AnswerDraft | AnswerOutcome
        try:
            async with deadline:
                result = await self._model.answer(
                    request,
                    queries=ActivityQueryRunners(
                        lapse_pattern=watch.watch(lookup.lapse_pattern),
                        lapse_context=watch.watch(lookup.lapse_context),
                        usage=watch.watch(lookup.usage),
                        target_transitions=watch.watch(lookup.target_transitions),
                    ),
                    # A question answered at once neither shows the text as
                    # it is written nor is stopped.
                    on_text=_ignore_text,
                    stop=asyncio.Event(),
                )
        except Exception as error:
            result = _failure(
                error, timed_out=deadline.expired(), query_outcome=watch.outcome
            )
            logger.warning(
                "agent answer failed",
                extra={
                    "operation": OPERATION,
                    "outcome": result.value,
                    "error_code": type(error).__name__,
                },
            )
        return AnswerAttempt(
            result=result, evidence=lookup.evidence, query_count=lookup.query_count
        )


class AskQuestion(UseCase):
    def __init__(
        self,
        *,
        attempts: QuestionAttempts,
        requests: AnswerRequests,
        writer: AnswerWriter,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        self._attempts = attempts
        self._requests = requests
        self._writer = writer
        self._dispatcher = dispatcher
        self._clock = clock

    async def execute(
        self, db_session: AsyncSession, question: NewQuestion
    ) -> Question:
        """The answered question; a resend of an answered question returns it
        without calling the model.

        Raises `AnswerUnavailableError` when no answer was made, and the
        errors of `QuestionAttempts.accept`.
        """
        started = perf_counter()
        reset_session(db_session)
        async with unit_of_work(db_session, self._dispatcher):
            pending = await self._attempts.accept(
                db_session, question, now=self._clock()
            )
        if not pending.is_pending():
            return pending

        attempt = await self._make_answer(db_session, pending)

        duration_ms = round((perf_counter() - started) * 1000)
        reset_session(db_session)
        async with unit_of_work(db_session, self._dispatcher):
            outcome, answered = await self._attempts.finish(
                db_session,
                pending=pending,
                attempt=attempt,
                duration_ms=duration_ms,
                now=self._clock(),
            )
        logger.info(
            "agent answer finished",
            extra={
                "operation": OPERATION,
                "outcome": outcome.value,
                "duration_ms": duration_ms,
            },
        )
        if answered is None:
            raise AnswerUnavailableError(outcome)
        return answered

    async def _make_answer(
        self, db_session: AsyncSession, pending: Question
    ) -> AnswerAttempt:
        reset_session(db_session)
        try:
            async with read_snapshot(db_session):
                request = await self._requests.build(db_session, pending)
        except AccountNotFoundError:
            # The account was deleted after the acceptance; the finish still
            # drops the acceptance.
            return AnswerAttempt(
                result=AnswerOutcome.QUERY_ERROR, evidence=(), query_count=0
            )
        return await self._writer.write(
            db_session, request, account_id=pending.account_id
        )

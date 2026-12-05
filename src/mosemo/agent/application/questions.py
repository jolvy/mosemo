"""질문하기: one question in three parts (ADR 0018, ADR 0019).

1. Acceptance (one `unit_of_work` on the request's DB session): the pending
   question is written and committed, or the stored answer of a resend is
   returned.
2. Answer making (`MakeAnswer`, on the answer job's lookup session): the prior
   turns are read in one `read_snapshot`, then the answer model runs under the
   answer time limit and calls the activity queries, each in its own snapshot.
3. Finish (`FinishAnswer`, one `unit_of_work` on a new session): the
   conversation attaches the answer or drops the acceptance, and the answer
   record is written.

Parts 2 and 3 run in the answer job, an asyncio task apart from the request:
the request waits for its end but neither its end nor a disconnect stops it.
A streamed question (`StreamQuestion`) is told the job's notes as they come.

답변 중단 (`StopAnswer`) only stores a stop mark on the pending question; the
answer job reads it (`CheckStop`) on a session of its own while it makes the
answer, stops the model and finishes with what was made by then.

Nothing here logs question, answer or title text.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, replace
from datetime import datetime
from time import perf_counter
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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
    AnswerListener,
    AnswerModelError,
    AnswerModelFailure,
    AnswerNote,
    AnswerRequest,
    AnswerUnavailableError,
    AnswerUsage,
    ConversationNotFoundError,
    EvidenceFound,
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
from mosemo.agent.infrastructure.conversations import (
    ConversationRepository,
    QuestionStopQuery,
)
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
# The outcomes whose model usage the usage policy is told: a saved answer and
# a question the account stopped, saved or not.
_USED = frozenset({AnswerOutcome.ANSWERED, AnswerOutcome.STOPPED})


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
        write the answer record; return the outcome and the answered question.

        Without its own acceptance a draft is not kept: `stopped` when the
        answer job saw a stop mark (the stop request dropped the acceptance
        after its wait), `expired` otherwise.
        """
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
            if outcome in _USED:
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
        discarded = (
            AnswerOutcome.STOPPED if attempt.stop_seen else AnswerOutcome.EXPIRED
        )
        if conversation is None:
            return discarded, None
        if draft.stopped and not draft.text:
            # Stopped before any text: the question is not kept.
            if conversation.cancel(
                question_id=pending.id, accepted_at=pending.accepted_at
            ):
                return AnswerOutcome.STOPPED, None
            return discarded, None
        try:
            answered = conversation.attach_answer(
                question_id=pending.id,
                accepted_at=pending.accepted_at,
                answer=Answer(
                    text=draft.text,
                    stopped=draft.stopped,
                    insufficient_evidence=answer_is_insufficient(attempt.evidence),
                    evidence=[evidence_to_json(item) for item in attempt.evidence],
                    answered_at=now,
                ),
                expiry=self._settings.acceptance_expiry,
            )
        except AnswerDiscardedError:
            return discarded, None
        if draft.stopped:
            return AnswerOutcome.STOPPED, answered
        return AnswerOutcome.ANSWERED, answered

    async def request_stop(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        question_id: UUID,
        now: datetime,
    ) -> Question | None:
        """The answered question unchanged, or the pending question now
        marked as stop requested; None when the account has no such question,
        also after its expired acceptance was dropped.

        Raises identity's `AccountNotFoundError` for a deleted account.
        """
        await self._accounts.ensure_active(db_session, account_id)
        conversation = await self._conversations.find_locked_by_question(
            db_session, account_id=account_id, question_id=question_id
        )
        if conversation is None:
            return None
        stored = conversation.request_stop(
            question_id=question_id,
            now=now,
            expiry=self._settings.acceptance_expiry,
        )
        await self._save_or_delete(db_session, conversation)
        return stored

    async def drop_unfinished_stop(
        self, db_session: AsyncSession, pending: Question
    ) -> Question | None:
        """After the stop wait: drop the stopped acceptance whose answer
        making did not finish, or return the question answered meanwhile.

        None when nothing is left to give: the acceptance was dropped, or the
        question is gone or accepted anew, which stays as it is.
        """
        conversation = await self._conversations.find_locked(
            db_session,
            account_id=pending.account_id,
            conversation_id=pending.conversation_id,
        )
        if conversation is None:
            return None
        if conversation.drop_unfinished_stop(
            question_id=pending.id, accepted_at=pending.accepted_at
        ):
            await self._save_or_delete(db_session, conversation)
            return None
        return conversation.answered_question(
            pending.id, accepted_at=pending.accepted_at
        )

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


def ignore_notes(note: AnswerNote) -> None:
    """The listener of an answer nobody watches as it is made."""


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
        self,
        db_session: AsyncSession,
        request: AnswerRequest,
        *,
        account_id: UUID,
        listener: AnswerListener,
        stop: asyncio.Event,
    ) -> AnswerAttempt:
        """Tells `listener` each answer evidence as its query records it and
        the model's text pieces and rollbacks as they come; once `stop` is
        set the model stops and its draft is what was made by then."""
        lookup = self._lookups.start(
            db_session,
            account_id,
            query_limit=self._settings.query_limit,
            on_evidence=lambda evidence: listener(EvidenceFound(evidence=evidence)),
        )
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
                    on_text=listener,
                    stop=stop,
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


class MakeAnswer(UseCase):
    """입력 준비와 모델 실행: the answer request in one read snapshot, then the
    model with its activity queries on the same session, outside any
    transaction."""

    def __init__(self, *, requests: AnswerRequests, writer: AnswerWriter) -> None:
        self._requests = requests
        self._writer = writer

    async def execute(
        self,
        db_session: AsyncSession,
        pending: Question,
        *,
        listener: AnswerListener,
        stop: asyncio.Event,
    ) -> AnswerAttempt:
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
            db_session,
            request,
            account_id=pending.account_id,
            listener=listener,
            stop=stop,
        )


class CheckStop(UseCase):
    """중단 표시 확인: whether a stop was requested for the answer job's own
    acceptance, in one short read snapshot."""

    def __init__(self, *, stops: QuestionStopQuery) -> None:
        self._stops = stops

    async def execute(self, db_session: AsyncSession, pending: Question) -> bool:
        async with read_snapshot(db_session):
            return await self._stops.stop_requested(
                db_session,
                account_id=pending.account_id,
                question_id=pending.id,
                accepted_at=pending.accepted_at,
            )


@dataclass(frozen=True, kw_only=True)
class AnswerEnd:
    """How an answer job ended: the answered question, or none with the
    outcome; no outcome when the job broke off before its finish."""

    outcome: AnswerOutcome | None = None
    answered: Question | None = None


class FinishAnswer(UseCase):
    """마무리: attaches the answer or drops the acceptance, and writes the
    answer record, in one write transaction."""

    def __init__(
        self,
        *,
        attempts: QuestionAttempts,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        self._attempts = attempts
        self._dispatcher = dispatcher
        self._clock = clock

    async def execute(
        self,
        db_session: AsyncSession,
        *,
        pending: Question,
        attempt: AnswerAttempt,
        duration_ms: int,
    ) -> AnswerEnd:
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
        return AnswerEnd(outcome=outcome, answered=answered)


class AnswerJob:
    """Makes and finishes the answer of one accepted question on sessions of
    its own; it only orders the two parts and opens no transaction."""

    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        make: MakeAnswer,
        check_stop: CheckStop,
        finish: FinishAnswer,
        settings: QuestionSettings,
    ) -> None:
        self._sessions = sessions
        self._make = make
        self._check_stop = check_stop
        self._finish = finish
        self._settings = settings

    async def run(
        self, pending: Question, *, started: float, listener: AnswerListener
    ) -> AnswerEnd:
        """The end of the answer; any exception but a cancellation is logged
        by its type alone and ends the job without an outcome, leaving the
        acceptance to expire. A stop check failing on the database or its
        connection is not such an exception: it is read again at the next
        interval. Only `listener` is told what the job notes as it makes the
        answer; nothing is kept of it."""
        end = AnswerEnd()
        try:
            async with self._sessions() as lookup_session:
                attempt = await self._make_watched(
                    lookup_session, pending, listener=listener
                )
                duration_ms = round((perf_counter() - started) * 1000)
                # The finish does not wait for the lookup session to close.
                async with self._sessions() as finish_session:
                    end = await self._finish.execute(
                        finish_session,
                        pending=pending,
                        attempt=attempt,
                        duration_ms=duration_ms,
                    )
        except Exception as error:
            # Only the type: a message may carry the question or answer text.
            logger.error(
                "agent answer broke off",
                extra={"operation": OPERATION, "error_code": type(error).__name__},
            )
        return end

    async def _make_watched(
        self,
        db_session: AsyncSession,
        pending: Question,
        *,
        listener: AnswerListener,
    ) -> AnswerAttempt:
        """Makes the answer on the lookup session `db_session` while the
        stop check runs beside it; the attempt remembers whether the check
        saw a stop mark. A check failing otherwise than on the database or
        its connection ends the making with its error."""
        stop = asyncio.Event()
        watch = asyncio.create_task(self._watch_stop(pending, stop))
        making = asyncio.create_task(
            self._make.execute(db_session, pending, listener=listener, stop=stop)
        )
        try:
            await asyncio.wait((watch, making), return_when=asyncio.FIRST_COMPLETED)
            if watch.done() and not making.done():
                # Returns once the stop is set, or raises the check's error;
                # a making that ended too keeps its attempt.
                watch.result()
            attempt = await making
            return replace(attempt, stop_seen=stop.is_set())
        finally:
            watch.cancel()
            making.cancel()
            # The lookup session is not used once this returns.
            await asyncio.wait((watch, making))

    async def _watch_stop(self, pending: Question, stop: asyncio.Event) -> None:
        """Sets `stop` once a stop is requested for the own acceptance; reads
        on a session apart from the lookup session. A read failing on the
        database or its connection is logged by its type alone and read
        again at the next interval; the stop request's drop after its wait
        covers a mark never seen."""
        interval = self._settings.stop_check_interval.total_seconds()
        async with self._sessions() as check_session:
            while True:
                try:
                    if await self._check_stop.execute(check_session, pending):
                        stop.set()
                        return
                except (SQLAlchemyError, OSError) as error:
                    logger.warning(
                        "agent stop check failed",
                        extra={
                            "operation": OPERATION,
                            "error_code": type(error).__name__,
                        },
                    )
                await asyncio.sleep(interval)


class AnswerTasks:
    """The answer jobs running in this process."""

    def __init__(self) -> None:
        self._running: set[asyncio.Task[AnswerEnd]] = set()

    def start(
        self, job: Coroutine[object, object, AnswerEnd]
    ) -> asyncio.Task[AnswerEnd]:
        task = asyncio.create_task(job)
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        return task

    async def wait_all(self) -> None:
        """Returns once no answer job is running."""
        while running := [task for task in self._running if not task.done()]:
            await asyncio.wait(running)

    async def cancel_all(self) -> None:
        """Cancels every running answer job and waits for them to end."""
        for task in self._running:
            task.cancel()
        await self.wait_all()


def _end_of(task: asyncio.Task[AnswerEnd]) -> AnswerEnd:
    """A cancelled job ends without an outcome too."""
    return AnswerEnd() if task.cancelled() else task.result()


class AskQuestion(UseCase):
    def __init__(
        self,
        *,
        attempts: QuestionAttempts,
        job: AnswerJob,
        tasks: AnswerTasks,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        self._attempts = attempts
        self._job = job
        self._tasks = tasks
        self._dispatcher = dispatcher
        self._clock = clock

    async def execute(
        self, db_session: AsyncSession, question: NewQuestion
    ) -> Question:
        """The answered question, also one stopped with text; a resend of an
        answered question returns it without calling the model.

        Accepts on the request's session, then waits for the answer job it
        starts; the job goes on when this waiting is cancelled.

        Raises `AnswerUnavailableError` when no answer was made, also when it
        was stopped before any text, and the errors of
        `QuestionAttempts.accept`.
        """
        started = perf_counter()
        reset_session(db_session)
        async with unit_of_work(db_session, self._dispatcher):
            pending = await self._attempts.accept(
                db_session, question, now=self._clock()
            )
        if not pending.is_pending():
            return pending

        task = self._tasks.start(
            self._job.run(pending, started=started, listener=ignore_notes)
        )
        await asyncio.wait((task,))
        end = _end_of(task)
        if end.answered is None:
            raise AnswerUnavailableError(end.outcome)
        return end.answered


@dataclass(frozen=True, kw_only=True)
class QuestionAccepted:
    """The question was just accepted: `question` is pending."""

    question: Question


@dataclass(frozen=True, kw_only=True)
class AnswerSaved:
    """The answer was stored: `question` is the answered question."""

    question: Question


@dataclass(frozen=True, kw_only=True)
class AnswerCancelled:
    """The answer was stopped before any text; the question is not kept."""

    question_id: UUID


@dataclass(frozen=True)
class AnswerFailed:
    """No answer was made; the question is not kept."""


# What a streamed question tells, in order: the acceptance of a new question,
# the answer job's notes, and one end.
type QuestionEvent = (
    QuestionAccepted
    | EvidenceFound
    | TextPiece
    | TextRollback
    | AnswerSaved
    | AnswerCancelled
    | AnswerFailed
)


async def _stored(answered: Question) -> AsyncIterator[QuestionEvent]:
    yield AnswerSaved(question=answered)


async def _made(
    pending: Question, notes: asyncio.Queue[AnswerNote | AnswerEnd]
) -> AsyncIterator[QuestionEvent]:
    yield QuestionAccepted(question=pending)
    while not isinstance(note := await notes.get(), AnswerEnd):
        yield note
    if note.answered is not None:
        yield AnswerSaved(question=note.answered)
    elif note.outcome is AnswerOutcome.STOPPED:
        yield AnswerCancelled(question_id=pending.id)
    else:
        yield AnswerFailed()


class StreamQuestion(UseCase):
    """질문하기 as it is made: the same acceptance and answer job as
    `AskQuestion`, with the job's notes handed on as they come."""

    def __init__(
        self,
        *,
        attempts: QuestionAttempts,
        job: AnswerJob,
        tasks: AnswerTasks,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        self._attempts = attempts
        self._job = job
        self._tasks = tasks
        self._dispatcher = dispatcher
        self._clock = clock

    async def execute(
        self, db_session: AsyncSession, question: NewQuestion
    ) -> AsyncIterator[QuestionEvent]:
        """The events of the question once it is accepted; a resend of an
        answered question has only its `AnswerSaved`, without calling the
        model.

        Accepts on the request's session and starts the answer job; the events
        of a new question begin with `QuestionAccepted` and end with
        `AnswerSaved`, `AnswerCancelled` (stopped before any text) or
        `AnswerFailed`, also when the job breaks off. The
        job tells only these events, never blocks on them, and goes on when
        nobody reads them.

        Raises the errors of `QuestionAttempts.accept`.
        """
        started = perf_counter()
        reset_session(db_session)
        async with unit_of_work(db_session, self._dispatcher):
            pending = await self._attempts.accept(
                db_session, question, now=self._clock()
            )
        if not pending.is_pending():
            return _stored(pending)

        notes: asyncio.Queue[AnswerNote | AnswerEnd] = asyncio.Queue()
        task = self._tasks.start(
            self._job.run(pending, started=started, listener=notes.put_nowait)
        )
        task.add_done_callback(lambda done: notes.put_nowait(_end_of(done)))
        return _made(pending, notes)


class StopProgress:
    """Reads, inside the caller's read snapshot, whether a stopped
    acceptance is still being made."""

    def __init__(
        self, *, stops: QuestionStopQuery, conversations: ConversationRepository
    ) -> None:
        self._stops = stops
        self._conversations = conversations

    async def read(
        self, db_session: AsyncSession, pending: Question
    ) -> tuple[bool, Question | None]:
        """Whether the acceptance is no longer being made, and then the
        question if it is answered."""
        if await self._stops.is_making(
            db_session,
            account_id=pending.account_id,
            question_id=pending.id,
            accepted_at=pending.accepted_at,
        ):
            return False, None
        conversation = await self._conversations.find(
            db_session,
            account_id=pending.account_id,
            conversation_id=pending.conversation_id,
        )
        if conversation is None:
            return True, None
        return True, conversation.answered_question(
            pending.id, accepted_at=pending.accepted_at
        )


class StopAnswer(UseCase):
    """답변 중단: marks the pending question as stop requested and waits for
    its answer job to finish, on the request's session one transaction after
    another; neither the switch for questions nor the usage policy applies.

    The answer job is told only through the stored stop mark.
    """

    def __init__(
        self,
        *,
        attempts: QuestionAttempts,
        progress: StopProgress,
        settings: QuestionSettings,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        self._attempts = attempts
        self._progress = progress
        self._settings = settings
        self._dispatcher = dispatcher
        self._clock = clock

    async def execute(
        self, db_session: AsyncSession, *, account_id: UUID, question_id: UUID
    ) -> Question | None:
        """The answered question once the stop is handled, also one answered
        before the request; None when nothing of the question is kept.

        A stop whose answer job does not finish within the stop wait drops
        the acceptance. Raises identity's `AccountNotFoundError` for a
        deleted account.
        """
        reset_session(db_session)
        async with unit_of_work(db_session, self._dispatcher):
            stored = await self._attempts.request_stop(
                db_session,
                account_id=account_id,
                question_id=question_id,
                now=self._clock(),
            )
        if stored is None or not stored.is_pending():
            return stored
        deadline = perf_counter() + self._settings.stop_wait.total_seconds()
        while perf_counter() < deadline:
            await asyncio.sleep(self._settings.stop_poll_interval.total_seconds())
            reset_session(db_session)
            async with read_snapshot(db_session):
                finished, answered = await self._progress.read(db_session, stored)
            if finished:
                return answered
        reset_session(db_session)
        async with unit_of_work(db_session, self._dispatcher):
            return await self._attempts.drop_unfinished_stop(db_session, stored)

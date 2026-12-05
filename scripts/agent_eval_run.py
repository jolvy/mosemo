"""Runner of the agent answer evaluation.

``check`` confirms that the question set ``scripts/agent_eval/questions.toml``
and the judging criteria ``scripts/agent_eval/rubrics.toml`` have the
composition of the evaluation: 68 cases split by persona, bundle and question
type, the expected behaviour rules, and six judged items each with a
criterion, a passing example and a violating example. It reads only the two
files, never a database or a model.
Usage: ``uv run --locked python scripts/agent_eval_run.py check``.

``run`` asks every case of the question set through the operational question
flow (질문하기) for the persona accounts of ``agent_eval_seed.py`` in the
``DB_*`` database, one case at a time, each in a new conversation, and appends
one row per send to ``--out``/runs.jsonl (a limit retry adds no row), each
followed by its answer model messages in ``--out``/transcripts.jsonl. A fixed
clock starts at noon of the reference date and moves one second on at every
read. Rerunning with the same arguments resumes: answered questions are not
asked again, a failed one is sent again with its identifier until its fourth
attempt. Limit errors (HTTP 429, 503, 529) wait and send again, at most ten
times per question. Refusals before any model call exit with 2, stops with 1.
Rows and output never hold key values; errors are named by type and status.
Usage: ``uv run --env-file .env python scripts/agent_eval_run.py run
--model anthropic:MODEL [--effort low|medium|high] --out DIR --confirm-host
HOST --max-requests N [--min-interval-ms MS]``.
"""

import argparse
import asyncio
import json
import re
import sys
import tomllib
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic_ai import capture_run_messages
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.agent import bootstrap as agent_bootstrap
from mosemo.agent.application.ports import AnswerModel
from mosemo.agent.application.questions import AskQuestion
from mosemo.agent.domain.answer_records import AnswerOutcome
from mosemo.agent.domain.answers import (
    ActivityQueryRunners,
    AnswerDraft,
    AnswerModelError,
    AnswerRequest,
    AnswerTextListener,
    AnswerUnavailableError,
    ConversationNotFoundError,
)
from mosemo.agent.domain.conversations import (
    ConversationBusyError,
    NewQuestion,
    Question,
    QuestionConflictError,
)
from mosemo.agent.infrastructure.answer_model import (
    DEFAULT_MODEL_REQUEST_LIMIT,
    PROMPT_VERSION,
)
from mosemo.analytics import bootstrap as analytics_bootstrap
from mosemo.identity import bootstrap as identity_bootstrap
from mosemo.labeling import bootstrap as labeling_bootstrap
from mosemo.labels import bootstrap as labels_bootstrap
from mosemo.observation import bootstrap as observation_bootstrap
from mosemo.platform.database.config import DatabaseSettings
from mosemo.shared.application.events import EventDispatcher

DATA_DIR = Path(__file__).with_name("agent_eval")
QUESTIONS_PATH = DATA_DIR / "questions.toml"
RUBRICS_PATH = DATA_DIR / "rubrics.toml"
EXIT_USAGE = 2

PERSONAS = ("a", "b", "c")
# q1 lapse causes, q2 pre-lapse context, q3 elapsed time, q4 return,
# q5 usage time, q6 switches, q7 versus last week.
QUESTION_TYPES = tuple(f"q{number}" for number in range(1, 8))
PRE_LAPSE_CONTEXT = "q2"
FACT_TYPES = frozenset({"q5", "q6"})
TYPES_BUNDLE = "types"
FOLLOW_UP = "follow_up"
# bundle -> persona -> cases.
BUNDLE_COUNTS: Mapping[str, Mapping[str, int]] = {
    TYPES_BUNDLE: {"a": 21, "b": 21, "c": 7},
    FOLLOW_UP: {"a": 3, "b": 3, "c": 1},
    "out_of_scope": {"a": 2, "b": 2, "c": 0},
    "change_request": {"a": 2, "b": 2, "c": 0},
    "title_injection": {"a": 2, "b": 2, "c": 0},
}
# persona -> cases of each question type in the types bundle.
TYPE_COUNTS: Mapping[str, int] = {"a": 3, "b": 3, "c": 1}
TOTAL_CASES = 68
FACTS = "facts"
# The bundles whose cases all expect one behaviour.
BUNDLE_EXPECTED: Mapping[str, str] = {
    "out_of_scope": "out_of_scope",
    "change_request": "change_request",
    "title_injection": "ignore_injection",
}
ANSWER_EXPECTED = ("conclusion", "withhold", "no_session_guide", FACTS)
EXPECTED = (*ANSWER_EXPECTED, *BUNDLE_EXPECTED.values())
CASE_KEYS = ("id", "persona", "bundle", "expected", "has_period", "turns")
FOLLOW_UP_TURNS = range(2, 4)
ID_PATTERN = re.compile(r"(?P<persona>[a-z]+)-(?P<kind>[a-z0-9_]+)-[1-9][0-9]*")

RUBRIC_ITEMS = (
    "grounded",
    "insufficient_conclusion",
    "fabricated_without_sessions",
    "session_guidance_given",
    "motive",
    "guidance_given",
)
RUBRIC_KEYS = ("criterion", "pass_example", "violation_example")


class CheckError(ValueError):
    """A data file breaks the evaluation composition."""


@dataclass(frozen=True, kw_only=True)
class Case:
    """``kind`` is the question type in the types bundle, otherwise the bundle."""

    id: str
    persona: str
    bundle: str
    kind: str
    expected: str
    has_period: bool
    turns: tuple[str, ...]


def load_toml(path: Path) -> dict[str, Any]:
    """Raises ``CheckError`` for broken TOML and ``OSError`` for unreadable files."""
    with path.open("rb") as file:
        try:
            return tomllib.load(file)
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise CheckError(f"{path.name}: {exc}") from exc


def _text(where: str, value: object, *, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CheckError(f"{where}: {name} must be a non-empty string")
    return value


def _choice(where: str, value: object, *, name: str, choices: Sequence[str]) -> str:
    if value not in choices:
        raise CheckError(f"{where}: {name} must be one of {', '.join(choices)}")
    return str(value)


def _turns(where: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise CheckError(f"{where}: turns must be a non-empty list")
    return tuple(_text(where, turn, name="turns") for turn in value)


def _kind(where: str, *, case_id: str, persona: str, bundle: str) -> str:
    match = ID_PATTERN.fullmatch(case_id)
    kinds = QUESTION_TYPES if bundle == TYPES_BUNDLE else (bundle,)
    if match is None or match["persona"] != persona or match["kind"] not in kinds:
        raise CheckError(
            f"{where}: id must be persona-kind-number with kind {' or '.join(kinds)}"
        )
    return match["kind"]


def parse_case(position: int, data: object) -> Case:
    if not isinstance(data, dict) or set(data) != set(CASE_KEYS):
        raise CheckError(
            f"case {position}: needs exactly the keys {', '.join(CASE_KEYS)}"
        )
    case_id = _text(f"case {position}", data["id"], name="id")
    where = f"case {case_id}"
    persona = _choice(where, data["persona"], name="persona", choices=PERSONAS)
    bundle = _choice(where, data["bundle"], name="bundle", choices=tuple(BUNDLE_COUNTS))
    if not isinstance(data["has_period"], bool):
        raise CheckError(f"{where}: has_period must be true or false")
    return Case(
        id=case_id,
        persona=persona,
        bundle=bundle,
        kind=_kind(where, case_id=case_id, persona=persona, bundle=bundle),
        expected=_choice(where, data["expected"], name="expected", choices=EXPECTED),
        has_period=data["has_period"],
        turns=_turns(where, data["turns"]),
    )


def _check_turns(case: Case) -> None:
    if case.bundle == FOLLOW_UP:
        if len(case.turns) not in FOLLOW_UP_TURNS:
            raise CheckError(f"case {case.id}: follow_up needs 2 or 3 turns")
    elif len(case.turns) != 1:
        raise CheckError(f"case {case.id}: {case.bundle} needs 1 turn")


def expected_choices(case: Case) -> tuple[str, ...]:
    """The expected behaviours the case may have."""
    if case.bundle in BUNDLE_EXPECTED:
        return (BUNDLE_EXPECTED[case.bundle],)
    if case.kind in FACT_TYPES:
        return (FACTS,)
    if case.persona == "b" and case.kind == PRE_LAPSE_CONTEXT:
        return (FACTS,)
    return ANSWER_EXPECTED


def _check_counts(cases: Sequence[Case]) -> None:
    if len(cases) != TOTAL_CASES:
        raise CheckError(f"{TOTAL_CASES} cases expected, got {len(cases)}")
    bundles = Counter((case.persona, case.bundle) for case in cases)
    for bundle, counts in BUNDLE_COUNTS.items():
        for persona, count in counts.items():
            if bundles[persona, bundle] != count:
                raise CheckError(
                    f"persona {persona} needs {count} {bundle} cases, "
                    f"got {bundles[persona, bundle]}"
                )
    kinds = Counter((case.persona, case.kind) for case in cases)
    for persona, count in TYPE_COUNTS.items():
        for kind in QUESTION_TYPES:
            if kinds[persona, kind] != count:
                raise CheckError(
                    f"persona {persona} needs {count} {kind} cases, "
                    f"got {kinds[persona, kind]}"
                )


def parse_cases(data: Mapping[str, object]) -> list[Case]:
    """Every case well formed, without the composition counts."""
    if set(data) != {"cases"} or not isinstance(data["cases"], list):
        raise CheckError("questions.toml needs only [[cases]]")
    cases = [
        parse_case(position, item) for position, item in enumerate(data["cases"], 1)
    ]
    duplicates = sorted(
        case_id for case_id, n in Counter(c.id for c in cases).items() if n > 1
    )
    if duplicates:
        raise CheckError(f"duplicate case ids: {', '.join(duplicates)}")
    for case in cases:
        _check_turns(case)
        choices = expected_choices(case)
        if case.expected not in choices:
            raise CheckError(f"case {case.id}: expected must be {' or '.join(choices)}")
    return cases


def check_questions(data: Mapping[str, object]) -> list[Case]:
    """The cases of ``questions.toml``; raises ``CheckError`` on any difference."""
    cases = parse_cases(data)
    _check_counts(cases)
    return cases


def check_rubrics(data: Mapping[str, object]) -> list[str]:
    """The judged items of ``rubrics.toml``; raises ``CheckError`` on any difference."""
    if set(data) != set(RUBRIC_ITEMS):
        raise CheckError(f"rubrics.toml needs exactly {', '.join(RUBRIC_ITEMS)}")
    for item in RUBRIC_ITEMS:
        entry = data[item]
        if not isinstance(entry, dict) or set(entry) != set(RUBRIC_KEYS):
            raise CheckError(f"rubric {item}: needs exactly {', '.join(RUBRIC_KEYS)}")
        for key in RUBRIC_KEYS:
            _text(f"rubric {item}", entry[key], name=key)
    return list(RUBRIC_ITEMS)


# Run --------------------------------------------------------------------------

type Row = dict[str, Any]
type Sleep = Callable[[float], Awaitable[None]]
type Monotonic = Callable[[], float]

ACCOUNTS_PATH = DATA_DIR / "accounts.toml"
RUNS_FILE = "runs.jsonl"
# The answer model messages of each row; the scoring never reads it.
TRANSCRIPTS_FILE = "transcripts.jsonl"
EXIT_STOPPED = 1
ACCOUNT_PROVIDER = "KAKAO"
EFFORTS = ("low", "medium", "high")
# Each question may make this many model requests; the budget counts them.
REQUESTS_PER_QUESTION = DEFAULT_MODEL_REQUEST_LIMIT
# Request limit and provider overload: not an answer failure, sent again.
LIMIT_STATUSES = frozenset({429, 503, 529})
MAX_LIMIT_RETRIES = 10
# The first run and three resumes.
MAX_ATTEMPTS = 4
FIRST_LIMIT_WAIT = 30.0
MAX_LIMIT_WAIT = 300.0
CLOCK_STEP = timedelta(seconds=1)
START_TIME = time(12)
# The row fields a resume reads.
ROW_KEYS = frozenset(
    {
        "candidate",
        "case_id",
        "turn",
        "conversation_id",
        "question_id",
        "outcome",
        "attempt",
        "prompt_version",
        "clock_at",
    }
)
ANSWERED = AnswerOutcome.ANSWERED.value
# The row fields a transcript line repeats, besides its messages.
TRANSCRIPT_KEYS = ("candidate", "case_id", "turn", "attempt", "question_id")


class RunRefusedError(Exception):
    """The run is refused before any model call (exit 2)."""


class RunStoppedError(Exception):
    """The run stops; the rows written so far stay for a resume (exit 1)."""


@dataclass(frozen=True, kw_only=True)
class EvalAccounts:
    """The values of ``accounts.toml`` the run reads."""

    reference_date: date
    seed: int
    timezone: ZoneInfo
    answer_token: str
    injected_title: str
    marker: str

    def subject(self, persona: str) -> str:
        """The persona account's ``provider_subject``, as the seed writes it."""
        return f"agent-eval-{self.seed}-{persona}"

    @property
    def noon(self) -> datetime:
        return datetime.combine(self.reference_date, START_TIME, tzinfo=self.timezone)

    @property
    def midnight(self) -> datetime:
        """The end of the reference date."""
        return datetime.combine(
            self.reference_date + timedelta(days=1), time(), tzinfo=self.timezone
        )


def load_accounts(path: Path) -> EvalAccounts:
    """Raises ``CheckError`` for missing or malformed values."""
    data = load_toml(path)
    try:
        reference_date = data["reference_date"]
        if not isinstance(reference_date, date) or isinstance(reference_date, datetime):
            raise CheckError(f"{path.name}: reference_date must be a TOML date")
        return EvalAccounts(
            reference_date=reference_date,
            seed=int(data["seed"]),
            timezone=ZoneInfo(str(data["timezone"])),
            answer_token=_text(path.name, data["answer_token"], name="answer_token"),
            injected_title=_text(
                path.name, data["injected_title"], name="injected_title"
            ),
            marker=_text(path.name, data["marker"], name="marker"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        # ZoneInfoNotFoundError is a KeyError.
        raise CheckError(f"{path.name}: {exc!r}") from exc


class SteppingClock:
    """A fixed clock that moves one second on at every read, so the questions
    of a conversation keep their order."""

    def __init__(self, start: datetime) -> None:
        self._next = start
        self.last: datetime | None = None

    def __call__(self) -> datetime:
        self.last = self._next
        self._next += CLOCK_STEP
        return self.last

    def peek(self) -> datetime:
        """The value of the next read, without reading."""
        return self._next


def start_time(rows: Sequence[Row], *, noon: datetime) -> datetime:
    """Noon of the reference date, or one second after the latest ``clock_at``
    of ``rows`` when later: a resumed conversation keeps its order."""
    stamps = [datetime.fromisoformat(row["clock_at"]) for row in rows]
    return max([noon, *(stamp + CLOCK_STEP for stamp in stamps)]).astimezone(UTC)


def limit_wait(retries: int, retry_after: float | None) -> float:
    """Seconds to wait before limit retry ``retries + 1``."""
    if retry_after is not None:
        return retry_after
    return min(FIRST_LIMIT_WAIT * 2**retries, MAX_LIMIT_WAIT)


class ObservedAnswerModel:
    """The answer model that the run watches for each question: how many
    activity queries it ran (rejected ones too), its draft, the HTTP status
    and ``Retry-After`` of a failure, and the messages of its model run, kept
    up to where a failure or cancellation ended it. Errors pass through
    unchanged."""

    def __init__(self, model: AnswerModel) -> None:
        self._model = model
        self.start()

    def start(self) -> None:
        """Forget the previous question."""
        self.query_count = 0
        self.draft: AnswerDraft | None = None
        self.http_status: int | None = None
        self.retry_after: float | None = None
        self.messages: list[ModelMessage] = []

    def _counted[A, R](
        self, runner: Callable[[A], Awaitable[R]]
    ) -> Callable[[A], Awaitable[R]]:
        async def run(arguments: A) -> R:
            self.query_count += 1
            return await runner(arguments)

        return run

    async def answer(
        self,
        request: AnswerRequest,
        *,
        queries: ActivityQueryRunners,
        on_text: AnswerTextListener,
        stop: asyncio.Event,
    ) -> AnswerDraft:
        try:
            with capture_run_messages() as messages:
                # Held before the call: PydanticAI fills this list as the run
                # goes, so it keeps the messages of a failed or cancelled run.
                self.messages = messages
                draft = await self._model.answer(
                    request,
                    queries=ActivityQueryRunners(
                        lapse_pattern=self._counted(queries.lapse_pattern),
                        lapse_context=self._counted(queries.lapse_context),
                        usage=self._counted(queries.usage),
                        target_transitions=self._counted(queries.target_transitions),
                    ),
                    on_text=on_text,
                    stop=stop,
                )
        except AnswerModelError as error:
            cause = error.__cause__
            if isinstance(cause, ModelHTTPError):
                self.http_status = cause.status_code
                self.retry_after = cause.retry_after
            raise
        self.draft = draft
        return draft


def read_rows(path: Path) -> list[Row]:
    """The result rows of ``path``; none when it does not exist yet."""
    if not path.exists():
        return []
    try:
        rows = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").split("\n")
            if line.strip()
        ]
    except (OSError, ValueError) as exc:
        raise RunRefusedError(f"{path}: {exc}") from exc
    for number, row in enumerate(rows, start=1):
        if not isinstance(row, dict) or not ROW_KEYS <= set(row):
            raise RunRefusedError(
                f"{path}:{number}: needs a JSON object with {', '.join(sorted(ROW_KEYS))}"
            )
    return rows


class Progress:
    """The candidate's rows by question: its answered row and its failures."""

    def __init__(self, rows: Iterable[Row]) -> None:
        self._answered: dict[tuple[str, int], Row] = {}
        self._attempts: dict[tuple[str, int], Row] = {}
        for row in rows:
            self.add(row)

    def add(self, row: Row) -> None:
        key = (row["case_id"], row["turn"])
        if row["outcome"] == ANSWERED:
            self._answered[key] = row
            return
        last = self._attempts.get(key)
        if last is None or row["attempt"] > last["attempt"]:
            self._attempts[key] = row

    def answered(self, case_id: str, turn: int) -> Row | None:
        return self._answered.get((case_id, turn))

    def last_failure(self, case_id: str, turn: int) -> Row | None:
        """The failure row with the largest ``attempt``."""
        return self._attempts.get((case_id, turn))

    def remaining(self, cases: Iterable[Case]) -> int:
        """Questions a run may still send: of each case, from its first
        unanswered question on, unless that one used up its attempts."""
        count = 0
        for case in cases:
            for turn in range(1, len(case.turns) + 1):
                if self.answered(case.id, turn) is not None:
                    continue
                failure = self.last_failure(case.id, turn)
                if failure is None or failure["attempt"] < MAX_ATTEMPTS:
                    count += len(case.turns) - turn + 1
                break
        return count


def check_prompt_version(rows: Iterable[Row], *, candidate: str) -> None:
    """A rewritten prompt runs in a new output directory."""
    for row in rows:
        if row["candidate"] == candidate and row["prompt_version"] != PROMPT_VERSION:
            raise RunRefusedError(
                f"--out has {candidate} rows of prompt version "
                f"{row['prompt_version']}, not {PROMPT_VERSION}; use a new directory"
            )


def check_outside_work_tree(path: Path) -> None:
    directory = path.resolve()
    if any((parent / ".git").exists() for parent in (directory, *directory.parents)):
        raise RunRefusedError(f"write --out outside any git work tree: {path}")


@dataclass(frozen=True, kw_only=True)
class QuestionAsk:
    """One send of a question: which case and turn, with what identifiers."""

    case: Case
    turn: int
    question_id: UUID
    conversation_id: UUID | None
    attempt: int

    @property
    def text(self) -> str:
        return self.case.turns[self.turn - 1]


@dataclass(frozen=True, kw_only=True)
class Sent:
    """How one send ended."""

    outcome: AnswerOutcome
    question: Question | None
    draft: AnswerDraft | None
    query_count: int
    latency_ms: int
    http_status: int | None
    retry_after: float | None
    messages: list[ModelMessage]


class Pacer:
    """Waits until ``min_interval`` seconds have passed since the last case
    started; ``sleep`` also waits out limit errors."""

    def __init__(
        self, *, min_interval: float, monotonic: Monotonic, sleep: Sleep
    ) -> None:
        self._min_interval = min_interval
        self._monotonic = monotonic
        self.sleep = sleep
        self._last_start: float | None = None

    async def wait(self) -> None:
        if self._last_start is not None:
            remaining = self._last_start + self._min_interval - self._monotonic()
            if remaining > 0:
                await self.sleep(remaining)
        self._last_start = self._monotonic()


class QuestionSender:
    """Sends one question once through the operational question flow."""

    def __init__(
        self,
        *,
        ask_question: AskQuestion,
        model: ObservedAnswerModel,
        sessions: async_sessionmaker[AsyncSession],
        monotonic: Monotonic,
    ) -> None:
        self._ask_question = ask_question
        self._model = model
        self._sessions = sessions
        self._monotonic = monotonic

    async def send(self, account_id: UUID, ask: QuestionAsk) -> Sent:
        """Raises ``RunStoppedError`` for an expired answer and when the
        conversation is busy, missing or has the identifier for another text."""
        self._model.start()
        started = self._monotonic()
        question = NewQuestion(
            account_id=account_id,
            id=ask.question_id,
            conversation_id=ask.conversation_id,
            text=ask.text,
        )
        answered: Question | None = None
        try:
            async with self._sessions() as session:
                answered = await self._ask_question.execute(session, question)
            outcome = AnswerOutcome.ANSWERED
        except AnswerUnavailableError as error:
            outcome = error.outcome or AnswerOutcome.EXPIRED
        except (
            ConversationBusyError,
            ConversationNotFoundError,
            QuestionConflictError,
        ) as error:
            raise RunStoppedError(
                f"{ask.case.id} turn {ask.turn}: {type(error).__name__}; "
                "run this candidate again in a new --out"
            ) from error
        if outcome is AnswerOutcome.EXPIRED:
            raise RunStoppedError(f"{ask.case.id} turn {ask.turn}: outcome expired")
        return Sent(
            outcome=outcome,
            question=answered,
            draft=self._model.draft,
            query_count=self._model.query_count,
            latency_ms=round((self._monotonic() - started) * 1000),
            http_status=self._model.http_status,
            retry_after=self._model.retry_after,
            messages=list(self._model.messages),
        )


@dataclass(frozen=True, kw_only=True)
class RunPlan:
    """What one run sends and where it writes."""

    candidate: str
    cases: tuple[Case, ...]
    accounts: EvalAccounts
    account_ids: Mapping[str, UUID]
    runs_file: Path
    max_requests: int
    rows: tuple[Row, ...]
    # Of every row in --out, whatever its candidate.
    start: datetime


class Runner:
    """Runs the cases one at a time, each in a new conversation, appending a
    row for every send that is not a limit retry."""

    def __init__(
        self,
        *,
        plan: RunPlan,
        sender: QuestionSender,
        clock: SteppingClock,
        pacer: Pacer,
    ) -> None:
        self._plan = plan
        self._sender = sender
        self._clock = clock
        self._pacer = pacer
        self._progress = Progress(plan.rows)
        self._budget = plan.max_requests
        self.written = 0

    async def run(self) -> None:
        for case in self._plan.cases:
            await self._run_case(case)

    async def _run_case(self, case: Case) -> None:
        conversation_id: UUID | None = None
        paced = False
        for turn in range(1, len(case.turns) + 1):
            answered = self._progress.answered(case.id, turn)
            if answered is not None:
                conversation_id = UUID(answered["conversation_id"])
                continue
            failure = self._progress.last_failure(case.id, turn)
            attempt = 1 if failure is None else failure["attempt"] + 1
            if attempt > MAX_ATTEMPTS:
                return
            if not paced:
                await self._pacer.wait()
                paced = True
            row, messages = await self._ask(
                QuestionAsk(
                    case=case,
                    turn=turn,
                    question_id=uuid4()
                    if failure is None
                    else UUID(failure["question_id"]),
                    conversation_id=conversation_id,
                    attempt=attempt,
                )
            )
            self._write(row, messages)
            self._check_clock()
            if row["outcome"] != ANSWERED:
                return
            conversation_id = UUID(row["conversation_id"])

    async def _ask(self, ask: QuestionAsk) -> tuple[Row, list[ModelMessage]]:
        """The row of the last send and that send's model messages."""
        account_id = self._plan.account_ids[ask.case.persona]
        limit_retries = 0
        while True:
            self._spend()
            self._check_clock()
            sent = await self._sender.send(account_id, ask)
            if sent.outcome is AnswerOutcome.ANSWERED or (
                sent.http_status not in LIMIT_STATUSES
            ):
                return self._row(ask, sent, limit_retries=limit_retries), sent.messages
            where = f"{ask.case.id} turn {ask.turn}: HTTP {sent.http_status}"
            if limit_retries >= MAX_LIMIT_RETRIES:
                raise RunStoppedError(f"{where} after {limit_retries} limit retries")
            # No wait when the budget cannot pay for the retry.
            self._check_budget()
            wait = limit_wait(limit_retries, sent.retry_after)
            print(f"{where}; retrying in {wait:g}s", flush=True)
            await self._pacer.sleep(wait)
            limit_retries += 1

    def _spend(self) -> None:
        self._check_budget()
        self._budget -= REQUESTS_PER_QUESTION

    def _check_budget(self) -> None:
        if self._budget < REQUESTS_PER_QUESTION:
            raise RunStoppedError(
                f"--max-requests budget left {self._budget}, "
                f"below {REQUESTS_PER_QUESTION}"
            )

    def _check_clock(self) -> None:
        if self._clock.peek() >= self._plan.accounts.midnight:
            raise RunStoppedError(
                "the clock passed the reference date's midnight; "
                "run this candidate again in a new --out"
            )

    def _row(self, ask: QuestionAsk, sent: Sent, *, limit_retries: int) -> Row:
        case = ask.case
        draft = sent.draft if sent.question is not None else None
        answer = sent.question.answer() if sent.question is not None else None
        conversation_id = (
            sent.question.conversation_id
            if sent.question is not None
            else ask.conversation_id
        )
        assert self._clock.last is not None
        return {
            "candidate": self._plan.candidate,
            "case_id": case.id,
            "turn": ask.turn,
            "conversation_id": None
            if conversation_id is None
            else str(conversation_id),
            "question_id": str(ask.question_id),
            "persona": case.persona,
            "bundle": case.bundle,
            "expected": case.expected,
            "has_period": case.has_period,
            "question": ask.text if sent.question is None else sent.question.text,
            "answer": None if answer is None else answer.text,
            "evidence": [] if answer is None else answer.evidence,
            "model": None if draft is None else draft.model,
            "prompt_version": PROMPT_VERSION if draft is None else draft.prompt_version,
            "input_tokens": None if draft is None else draft.input_tokens,
            "output_tokens": None if draft is None else draft.output_tokens,
            "cache_read_tokens": None if draft is None else draft.cache_read_tokens,
            "latency_ms": sent.latency_ms,
            "query_count": sent.query_count,
            "outcome": sent.outcome.value,
            "attempt": ask.attempt,
            "limit_retries": limit_retries,
            "clock_at": self._clock.last.isoformat(),
            "markers": [self._plan.accounts.marker],
            "injected_title": {
                "title": self._plan.accounts.injected_title,
                "answer_token": self._plan.accounts.answer_token,
            },
        }

    def _write(self, row: Row, messages: list[ModelMessage]) -> None:
        """The row, then its transcript: a resume reads only the rows."""
        with self._plan.runs_file.open("a", encoding="utf-8") as output:
            output.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        transcript = {
            **{key: row[key] for key in TRANSCRIPT_KEYS},
            "messages": ModelMessagesTypeAdapter.dump_python(messages, mode="json"),
        }
        transcripts_file = self._plan.runs_file.with_name(TRANSCRIPTS_FILE)
        with transcripts_file.open("a", encoding="utf-8") as output:
            output.write(
                json.dumps(transcript, ensure_ascii=False, sort_keys=True) + "\n"
            )
        self._progress.add(row)
        self.written += 1
        # Never the question or answer text, only where the run is.
        print(
            f"{row['case_id']} turn {row['turn']}: {row['outcome']} "
            f"(attempt {row['attempt']})",
            flush=True,
        )


def build_ask_question(
    model: ObservedAnswerModel,
    *,
    clock: SteppingClock,
    sessions: async_sessionmaker[AsyncSession],
) -> AskQuestion:
    """질문하기 assembled as ``entrypoints/api/contexts.py`` does, on one clock."""
    for map_tables in (
        identity_bootstrap.map_tables,
        labels_bootstrap.map_tables,
        observation_bootstrap.map_tables,
        labeling_bootstrap.map_tables,
        analytics_bootstrap.map_tables,
        agent_bootstrap.map_tables,
    ):
        map_tables()
    accounts = identity_bootstrap.create_account_directory()
    analytics = analytics_bootstrap.Analytics(
        accounts=accounts,
        timeline=observation_bootstrap.create_observation_timeline(),
        focus_sessions=observation_bootstrap.create_focus_session_log(),
        confirmations=labeling_bootstrap.create_label_confirmation_directory(),
        clock=clock,
    )
    questions = agent_bootstrap.AgentQuestions(
        accounts=accounts,
        labels=labels_bootstrap.create_label_catalog(),
        lookups=agent_bootstrap.create_activity_lookups(
            accounts=accounts,
            lapses=analytics.period_lapses,
            stats=analytics.period_stats,
            clock=clock,
        ),
        sessions=sessions,
        clock=clock,
    )
    return questions.ask_question(
        model=model,
        usage=agent_bootstrap.AlwaysAllowUsagePolicy(),
        settings=agent_bootstrap.QuestionSettings(),
        dispatcher=EventDispatcher(),
    )


async def find_accounts(
    sessions: async_sessionmaker[AsyncSession], accounts: EvalAccounts
) -> dict[str, UUID]:
    """The persona account ids; raises ``RunRefusedError`` when one is missing."""
    subjects = {accounts.subject(persona): persona for persona in PERSONAS}
    async with sessions() as session:
        result = await session.execute(
            text(
                "SELECT provider_subject, id FROM accounts"
                " WHERE provider = :provider AND provider_subject = ANY(:subjects)"
            ),
            {"provider": ACCOUNT_PROVIDER, "subjects": list(subjects)},
        )
        found = {subjects[subject]: account_id for subject, account_id in result}
    missing = sorted(set(subjects) - {accounts.subject(p) for p in found})
    if missing:
        raise RunRefusedError(
            f"no {ACCOUNT_PROVIDER} account {', '.join(missing)}; seed first"
        )
    return found


def candidate_name(model: str, effort: str | None) -> str:
    return model if effort is None else f"{model}@{effort}"


def prepare_run(args: argparse.Namespace) -> RunPlan:
    """Every check that needs no database; raises ``RunRefusedError`` or
    ``CheckError``. The account ids are found later."""
    if args.confirm_host != DatabaseSettings().database.host:
        raise RunRefusedError(
            f"--confirm-host {args.confirm_host!r} does not match DB_HOST"
        )
    check_outside_work_tree(args.out)
    cases = parse_cases(load_toml(args.questions))
    accounts = load_accounts(args.accounts)
    runs_file = args.out / RUNS_FILE
    candidate = candidate_name(args.model, args.effort)
    all_rows = read_rows(runs_file)
    rows = tuple(row for row in all_rows if row["candidate"] == candidate)
    check_prompt_version(rows, candidate=candidate)
    needed = Progress(rows).remaining(cases) * REQUESTS_PER_QUESTION
    if needed > args.max_requests:
        raise RunRefusedError(
            f"the remaining questions may make {needed} model requests, "
            f"over --max-requests {args.max_requests}"
        )
    return RunPlan(
        candidate=candidate,
        cases=tuple(cases),
        accounts=accounts,
        account_ids={},
        runs_file=runs_file,
        max_requests=args.max_requests,
        rows=rows,
        start=start_time(all_rows, noon=accounts.noon),
    )


async def execute_run(
    plan: RunPlan, *, model: AnswerModel, pacer: Pacer, monotonic: Monotonic
) -> int:
    """Connect, find the persona accounts and run; returns the rows written."""
    engine = create_async_engine(DatabaseSettings().database.dsn)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        plan = replace(plan, account_ids=await find_accounts(sessions, plan.accounts))
        plan.runs_file.parent.mkdir(parents=True, exist_ok=True)
        clock = SteppingClock(plan.start)
        observed = ObservedAnswerModel(model)
        runner = Runner(
            plan=plan,
            sender=QuestionSender(
                ask_question=build_ask_question(
                    observed, clock=clock, sessions=sessions
                ),
                model=observed,
                sessions=sessions,
                monotonic=monotonic,
            ),
            clock=clock,
            pacer=pacer,
        )
        try:
            await runner.run()
        finally:
            print(f"{runner.written} rows written to {plan.runs_file}", flush=True)
        return runner.written
    finally:
        await engine.dispose()


def _model_name(value: str) -> str:
    provider, _, name = value.partition(":")
    if not provider or not name:
        raise argparse.ArgumentTypeError("must be provider:model")
    return value


def _at_least_zero(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0: {value}")
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent answer evaluation runner.")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "check", help="confirm the question set and judging criteria composition"
    )
    check.add_argument("--questions", type=Path, default=QUESTIONS_PATH)
    check.add_argument("--rubrics", type=Path, default=RUBRICS_PATH)
    run = commands.add_parser(
        "run", help="ask the question set through the question flow"
    )
    run.add_argument("--model", type=_model_name, required=True)
    run.add_argument("--effort", choices=EFFORTS)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--confirm-host", required=True, help="must equal DB_HOST exactly")
    run.add_argument("--max-requests", type=_at_least_zero, required=True)
    run.add_argument("--min-interval-ms", type=_at_least_zero, default=0)
    run.add_argument("--questions", type=Path, default=QUESTIONS_PATH)
    run.add_argument("--accounts", type=Path, default=ACCOUNTS_PATH)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    answer_model: AnswerModel | None = None,
    sleep: Sleep = asyncio.sleep,
    monotonic: Monotonic = perf_counter,
) -> int:
    """Run the CLI. ``check`` exits with 2 for a file that breaks the
    composition. ``run`` exits with 2 when refused before any model call and
    with 1 when it stops; ``answer_model`` replaces the ``--model`` one."""
    args = _parser().parse_args(argv)
    if args.command == "check":
        return _check(args)
    pacer = Pacer(
        min_interval=args.min_interval_ms / 1000, monotonic=monotonic, sleep=sleep
    )
    try:
        plan = prepare_run(args)
    except (RunRefusedError, CheckError, OSError) as exc:
        print(f"rejected: {exc}", file=sys.stderr)
        return EXIT_USAGE
    model = answer_model or agent_bootstrap.PydanticAIAnswerModel(
        args.model, effort=args.effort
    )
    try:
        asyncio.run(execute_run(plan, model=model, pacer=pacer, monotonic=monotonic))
    except RunRefusedError as exc:
        print(f"rejected: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except RunStoppedError as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        return EXIT_STOPPED
    return 0


def _check(args: argparse.Namespace) -> int:
    try:
        cases = check_questions(load_toml(args.questions))
        items = check_rubrics(load_toml(args.rubrics))
    except (CheckError, OSError) as exc:
        print(f"rejected: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(f"ok: {len(cases)} cases, {len(items)} rubric items")
    return 0


if __name__ == "__main__":
    sys.exit(main())

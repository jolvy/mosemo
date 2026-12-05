"""Similar confirmations (R8) for an unseen app or site: the hybrid ranking
query and the proposal flow around the target embedding (#482, AC-2020,
AC-2)."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.identity.bootstrap import create_account_directory, create_device_directory
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.devices import Device
from mosemo.labeling.application import proposals
from mosemo.labeling.application.confirmations import LabelSelection
from mosemo.labeling.application.proposals import summarize_context
from mosemo.labeling.bootstrap import Labeling
from mosemo.labeling.domain.suggestions import SuggestionInput, SuggestionResult
from mosemo.labeling.infrastructure.embeddings import (
    GEMINI_EMBEDDING_MODEL,
    SIMILAR_CANDIDATE_LIMIT,
    ActivityEmbedding,
    ActivityEmbeddingStore,
    SimilarConfirmationQuery,
)
from mosemo.labeling.infrastructure.suggestions import JevLabelSuggester
from mosemo.labeling.infrastructure.tables import (
    activity_label_confirmations,
    activity_label_proposals,
    label_activity_embeddings,
)
from mosemo.labels.bootstrap import create_label_catalog
from mosemo.labels.domain.labels import default_labels
from mosemo.labels.infrastructure.labels import LabelRepository
from mosemo.observation.application.activities import RecordActivity
from mosemo.observation.bootstrap import create_observation_timeline
from mosemo.observation.domain.activities import ActivityRecord, RecordType
from mosemo.observation.public import ObservedSegment
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.domain.timezones import Timezone
from tests.support.clock import FakeClock
from tests.support.identity import delete_accounts
from tests.support.labeling import FailingEmbedder
from tests.support.purge import START, add_records, new_account, new_device

T = datetime(2026, 9, 14, tzinfo=UTC)
LATER = T + timedelta(hours=1)
TARGET = "aaaa bbbb"


def basis(index: int) -> list[float]:
    """A 768-value unit vector along `index`; two different ones are
    orthogonal (cosine distance 1)."""
    return [1.0 if position == index else 0.0 for position in range(768)]


def between(first: int, second: int) -> list[float]:
    """Halfway between two unit vectors: closer than either other vector."""
    return [1.0 if position in {first, second} else 0.0 for position in range(768)]


# --- The R8 query ------------------------------------------------------------


async def seed(
    session: AsyncSession,
    account_id: UUID,
    rows: Sequence[tuple[str | None, int, int]],
) -> list[UUID]:
    """One confirmation per `(activity, minute, id)`: `updated_at` is `START`
    plus `minute` and the ID is `UUID(int=id)`. Returns the first event IDs."""
    device_id = await new_device(session, account_id)
    event_ids = await add_records(session, device_id, len(rows))
    await session.execute(
        insert(activity_label_confirmations),
        [
            {
                "id": UUID(int=confirmation_id),
                "account_id": account_id,
                "first_event_id": event_id,
                "segment_version": "v1",
                "label_id": None,
                "confirmed_at": START,
                "updated_at": START + timedelta(minutes=minute),
                "activity": activity,
            }
            for event_id, (activity, minute, confirmation_id) in zip(
                event_ids, rows, strict=True
            )
        ],
    )
    return event_ids


async def embed_stored(
    session: AsyncSession, account_id: UUID, vectors: dict[str, list[float]]
) -> None:
    await ActivityEmbeddingStore().add_all(
        session,
        [
            ActivityEmbedding(
                account_id=account_id,
                activity=activity,
                embedding=vector,
                model=GEMINI_EMBEDDING_MODEL,
            )
            for activity, vector in vectors.items()
        ],
    )


async def similar(
    session: AsyncSession,
    account_id: UUID,
    embedding: list[float] | None,
    *,
    exclude: UUID | None = None,
) -> list[UUID]:
    return await SimilarConfirmationQuery().list_first_event_ids(
        session,
        account_id,
        exclude_first_event_id=exclude or uuid4(),
        activity=TARGET,
        embedding=embedding,
    )


async def mixed_candidates(session: AsyncSession) -> tuple[UUID, dict[str, UUID]]:
    """P matches the text only, Q the embedding only, R both partly and S
    neither; Q and S are text ties ordered by `updated_at`.

    Text ranks: P 1, R 2 (similarity 1/3), S 3, Q 4. Embedding ranks: Q 1
    (distance 0), R 2. Scores: R 1/62+1/62 > Q 1/64+1/61 > P 1/61 > S 1/63.
    """
    account_id = await new_account(session)
    p, q, r, s = await seed(
        session,
        account_id,
        [
            ("aaaa bbbb", 1, 1),
            ("xxxx yyyy", 2, 2),
            ("aaaa zzzz", 3, 3),
            ("qqqq wwww", 4, 4),
        ],
    )
    await embed_stored(
        session,
        account_id,
        {"xxxx yyyy": basis(0), "aaaa zzzz": between(0, 1)},
    )
    # Another account's embedding of the same text is not joined.
    other_id = await new_account(session)
    await embed_stored(session, other_id, {"aaaa bbbb": basis(0)})
    return account_id, {"P": p, "Q": q, "R": r, "S": s}


@pytest.mark.asyncio
async def test_candidates_with_and_without_embeddings_are_ranked_together(
    integration_session: AsyncSession,
) -> None:
    account_id, ids = await mixed_candidates(integration_session)

    assert await similar(integration_session, account_id, basis(0)) == [
        ids["R"],
        ids["Q"],
        ids["P"],
        ids["S"],
    ]


@pytest.mark.asyncio
async def test_without_a_target_embedding_only_character_overlap_ranks(
    integration_session: AsyncSession,
) -> None:
    account_id, ids = await mixed_candidates(integration_session)

    assert await similar(integration_session, account_id, None) == [
        ids["P"],
        ids["R"],
        ids["S"],
        ids["Q"],
    ]


@pytest.mark.asyncio
async def test_equal_similarity_distance_and_score_follow_the_tie_rules(
    integration_session: AsyncSession,
) -> None:
    """U and V tie on similarity, distance and `updated_at`, so the larger ID
    ranks first; W and X tie on similarity and distance, so the later one
    ranks first. U and X then tie on score (1/61+1/63), as do V and W
    (1/62+1/64), and the later `updated_at` comes first."""
    session = integration_session
    account_id = await new_account(session)
    u, v, w, x = await seed(
        session,
        account_id,
        [
            ("aaaa zzzz", 3, 20),
            ("aaaa yyyy", 3, 10),
            ("aaaa bbbb", 1, 30),
            ("bbbb aaaa", 2, 40),
        ],
    )
    await embed_stored(
        session,
        account_id,
        {
            "aaaa zzzz": basis(0),
            "aaaa yyyy": basis(0),
            "aaaa bbbb": basis(1),
            "bbbb aaaa": basis(2),
        },
    )

    first = await similar(session, account_id, basis(0))

    assert first == [u, x, v, w]
    assert await similar(session, account_id, basis(0)) == first


@pytest.mark.asyncio
async def test_candidates_are_the_latest_per_activity_within_the_latest_confirmations(
    integration_session: AsyncSession,
) -> None:
    """The target is left out before the range is counted; the oldest
    confirmation falls outside the range and an older duplicate of an
    activity context is not a candidate, even one equal to the target."""
    session = integration_session
    account_id = await new_account(session)
    nulls = SIMILAR_CANDIDATE_LIMIT - 3
    rows: list[tuple[str | None, int, int]] = [
        ("aaaa zzzz", 0, 1),  # outside the range
        ("cccc dddd", 1, 2),  # the oldest one inside it
        *((None, 2, 100 + index) for index in range(nulls)),
        ("aaaa bbbb", 3, 3),  # an older duplicate
        ("aaaa bbbb", 4, 4),
        ("aaaa bbbb", 5, 5),  # the target
    ]
    event_ids = await seed(session, account_id, rows)

    found = await similar(session, account_id, None, exclude=event_ids[-1])

    assert found == [event_ids[-2], event_ids[1]]


# --- The proposal flow -------------------------------------------------------


class RecordingSuggester:
    def __init__(self, label_id: UUID | None) -> None:
        self.label_id = label_id
        self.inputs: list[SuggestionInput] = []

    async def suggest(self, request: SuggestionInput) -> SuggestionResult:
        self.inputs.append(request)
        return SuggestionResult(
            label_id=self.label_id,
            provider="typesafe",
            model="jev-1.14.0",
            prompt_version="v3",
            input_tokens=100,
            output_tokens=3,
            confidence=0.8,
        )


class VectorEmbedder:
    """Answers `vector`; records each call and, with a `session`, whether it
    had a transaction open. `on_call` runs before answering."""

    def __init__(
        self,
        vector: list[float],
        *,
        on_call: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.vector = vector
        self.on_call = on_call
        self.calls: list[list[str]] = []
        self.session: AsyncSession | None = None
        self.in_transaction: list[bool] = []

    async def embed(self, activities: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(activities))
        if self.session is not None:
            self.in_transaction.append(self.session.in_transaction())
        if self.on_call is not None:
            await self.on_call()
        return [self.vector for _ in activities]


def captured(value: str | None) -> dict[str, object]:
    return (
        {"status": "absent"}
        if value is None
        else {"status": "captured", "value": value}
    )


def detailed(*, bundle_id: str, name: str, url: str | None = None) -> dict[str, object]:
    return {
        "kind": "detailed",
        "app": {"bundleId": captured(bundle_id), "name": captured(name)},
        "window": {"status": "absent"},
        "web": (
            {"kind": "not_applicable"}
            if url is None
            else {
                "kind": "browser",
                "tabTitle": {"status": "absent"},
                "url": captured(url),
            }
        ),
    }


def app(index: int) -> dict[str, object]:
    return detailed(bundle_id=f"com.example.app{index}", name=f"App {index}")


NEWS = detailed(
    bundle_id="com.example.browser",
    name="Browser",
    url="https://news.example.org/today",
)
OPAQUE: dict[str, object] = {"kind": "opaque"}


class FlowAccount:
    """An account with the default labels and one device, recorded as segments."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory
        self.id: UUID
        self.device_id: UUID
        self.labels: list[Any] = []
        self.sequence = 0

    async def create(self) -> None:
        async with self.session_factory() as session:
            account = Account(
                provider=AccountProvider.KAKAO, provider_subject=f"similar-{uuid4()}"
            )
            session.add(account)
            await session.flush()
            device = Device(account_id=account.id, idempotency_key=uuid4())
            session.add(device)
            self.id = account.id
            self.device_id = device.id
            self.labels = default_labels(account.id)
            LabelRepository().add_all(session, self.labels)
            await session.commit()

    async def record(self, *contexts: dict[str, object]) -> list[UUID]:
        """Observations ten seconds apart; returns their event IDs."""
        records = []
        for context in contexts:
            self.sequence += 1
            records.append(
                ActivityRecord(
                    event_id=uuid4(),
                    device_id=self.device_id,
                    sequence=self.sequence,
                    record_type=RecordType.ACTIVITY_OBSERVATION,
                    observed_at=T + timedelta(seconds=10 * self.sequence),
                    timezone_id=Timezone.ASIA_SEOUL,
                    utc_offset_minutes=540,
                    payload={"context": context},
                )
            )
        record = RecordActivity(
            accounts=create_account_directory(),
            devices=create_device_directory(),
            dispatcher=EventDispatcher(),
            clock=FakeClock(T + timedelta(minutes=30)),
        )
        async with self.session_factory() as session:
            for item in records:
                await record.execute(session, account_id=self.id, record=item)
            await session.commit()
        return [item.event_id for item in records]

    def labeling(self) -> Labeling:
        return Labeling(
            accounts=create_account_directory(),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
            dispatcher=EventDispatcher(),
            clock=FakeClock(LATER),
        )

    async def segment(self, first_event_id: UUID) -> ObservedSegment:
        async with self.session_factory() as session:
            segment = await create_observation_timeline().find_by_first_event(
                session, account_id=self.id, first_event_id=first_event_id, now=LATER
            )
        assert segment is not None
        return segment

    async def confirm(self, first_event_id: UUID, label_id: UUID | None) -> None:
        segment = await self.segment(first_event_id)
        assert segment.version is not None
        async with self.session_factory() as session:
            await self.labeling().confirm_segment_label.execute(
                session,
                account_id=self.id,
                selection=LabelSelection(segment.id, segment.version, label_id),
            )

    async def set_confirmation(self, first_event_id: UUID, **values: object) -> None:
        async with self.session_factory() as session:
            await session.execute(
                update(activity_label_confirmations)
                .where(
                    activity_label_confirmations.c.account_id == self.id,
                    activity_label_confirmations.c.first_event_id == first_event_id,
                )
                .values(**values)
            )
            await session.commit()

    async def confirmation_ids(self) -> dict[UUID, UUID]:
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    select(
                        activity_label_confirmations.c.first_event_id,
                        activity_label_confirmations.c.id,
                    ).where(activity_label_confirmations.c.account_id == self.id)
                )
            ).all()
        return {row.first_event_id: row.id for row in rows}

    async def store_embeddings(self, vectors: dict[str, list[float]]) -> None:
        async with self.session_factory() as session:
            await embed_stored(session, self.id, vectors)
            await session.commit()

    async def propose(
        self,
        first_event_id: UUID,
        embedder: Any,
        suggester: RecordingSuggester | None = None,
    ) -> SuggestionInput:
        suggester = suggester or RecordingSuggester(self.labels[0].id)
        propose = self.labeling().label_proposals(suggester, embedder).propose_label
        async with self.session_factory() as session:
            if isinstance(embedder, VectorEmbedder):
                embedder.session = session
            assert await propose.execute(
                session, account_id=self.id, first_event_id=first_event_id
            )
        return suggester.inputs[-1]

    async def proposal(self, first_event_id: UUID) -> Any:
        async with self.session_factory() as session:
            return (
                await session.execute(
                    select(activity_label_proposals).where(
                        activity_label_proposals.c.account_id == self.id,
                        activity_label_proposals.c.first_event_id == first_event_id,
                    )
                )
            ).one()

    async def stored_embeddings(self) -> dict[str, Any]:
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    select(label_activity_embeddings).where(
                        label_activity_embeddings.c.account_id == self.id
                    )
                )
            ).all()
        return {row.activity: row for row in rows}


@pytest_asyncio.fixture
async def session_factory(
    integration_database_url: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(integration_database_url)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def account(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[FlowAccount]:
    created = FlowAccount(session_factory)
    await created.create()
    yield created
    async with session_factory() as session:
        await session.execute(delete_accounts(created.id))
        await session.commit()


def state_of(request: SuggestionInput) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        JevLabelSuggester.body(request, unclassified="미분류")["state"],
    )


def ids_of(request_examples: Sequence[Any]) -> list[UUID]:
    return [example.confirmation_id for example in request_examples]


async def eight_unseen_candidates(account: FlowAccount) -> tuple[list[UUID], UUID]:
    """Confirmations c1..c8 of other apps, c8 the latest and invalid, and the
    unseen target. Their activities share nothing with the target's, so the
    text ranks follow `updated_at`: c8 first, c1 last."""
    *candidates, target, _ = await account.record(
        *(app(index) for index in range(1, 9)), NEWS, OPAQUE
    )
    for minute, first_event_id in enumerate(candidates, start=1):
        await account.confirm(first_event_id, account.labels[1].id)
        await account.set_confirmation(
            first_event_id,
            activity=f"zzqv {minute}",
            updated_at=T + timedelta(minutes=minute),
        )
    await account.set_confirmation(candidates[-1], segment_version="stale")
    ids = await account.confirmation_ids()
    return [ids[first_event_id] for first_event_id in candidates], target


@pytest.mark.asyncio
async def test_an_unseen_site_gets_similar_examples_and_recent_ones_without_them(
    account: FlowAccount,
) -> None:
    """c1 (distance 0) and c2 (distance 1) add an embedding rank to their low
    text ranks: c1 1/68+1/61, c2 1/67+1/62, then c8..c3 by text. c8 is
    invalid and the sixth valid one is the last similar example."""
    c, target = await eight_unseen_candidates(account)
    await account.store_embeddings({"zzqv 1": basis(0), "zzqv 2": basis(1)})
    embedder = VectorEmbedder(basis(0))

    request = await account.propose(target, embedder)

    similar_ids = [c[0], c[1], c[6], c[5], c[4], c[3]]
    assert embedder.calls == [[summarize_context(NEWS)]]
    assert not request.seen_app_or_site
    assert ids_of(request.similar_examples) == similar_ids
    assert ids_of(request.recent_examples) == [c[2]]
    state = state_of(request)
    assert list(state) == [
        "labels",
        "similar_confirmed_examples",
        "recent_confirmed_examples",
        "preceding_activities",
        "activity",
    ]
    assert [item["activity"] for item in state["similar_confirmed_examples"]] == [
        "zzqv 1",
        "zzqv 2",
        "zzqv 7",
        "zzqv 6",
        "zzqv 5",
        "zzqv 4",
    ]
    proposal = await account.proposal(target)
    assert proposal.status == "ready"
    assert proposal.retrieved_example_ids == [
        str(confirmation_id) for confirmation_id in [*similar_ids, c[2]]
    ]


@pytest.mark.asyncio
async def test_an_embedder_failure_ranks_by_character_overlap_and_the_proposal_is_ready(
    account: FlowAccount,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Alembic's logging setup, run by the database fixture, disables loggers
    # that already exist.
    monkeypatch.setattr(proposals.logger, "disabled", False)
    caplog.set_level(logging.WARNING, logger="mosemo.labeling")
    c, target = await eight_unseen_candidates(account)
    await account.store_embeddings({"zzqv 1": basis(0), "zzqv 2": basis(1)})
    embedder = FailingEmbedder()

    request = await account.propose(target, embedder)

    assert len(embedder.calls) == 1
    assert ids_of(request.similar_examples) == [c[6], c[5], c[4], c[3], c[2], c[1]]
    assert ids_of(request.recent_examples) == [c[0]]
    assert (
        "target activity embedding failed: Gemini could not be reached" in caplog.text
    )
    proposal = await account.proposal(target)
    assert (proposal.status, proposal.attempt_count) == ("ready", 1)
    assert summarize_context(NEWS) not in await account.stored_embeddings()


@pytest.mark.asyncio
async def test_a_failed_store_keeps_the_received_embedding_for_this_proposal(
    account: FlowAccount,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(proposals.logger, "disabled", False)
    caplog.set_level(logging.WARNING, logger="mosemo.labeling")
    c, target = await eight_unseen_candidates(account)
    await account.store_embeddings({"zzqv 1": basis(0), "zzqv 2": basis(1)})

    async def fail_to_store(*_: object) -> None:
        raise SQLAlchemyError("not stored")

    monkeypatch.setattr(ActivityEmbeddingStore, "add_all", fail_to_store)

    request = await account.propose(target, VectorEmbedder(basis(0)))

    assert ids_of(request.similar_examples) == [c[0], c[1], c[6], c[5], c[4], c[3]]
    assert "target activity embedding failed: SQLAlchemyError" in caplog.text
    proposal = await account.proposal(target)
    assert (proposal.status, proposal.attempt_count) == ("ready", 1)
    assert summarize_context(NEWS) not in await account.stored_embeddings()


@pytest.mark.asyncio
async def test_an_account_without_recorded_activities_skips_the_embedder(
    account: FlowAccount,
) -> None:
    first, second, target, _ = await account.record(app(1), app(2), NEWS, OPAQUE)
    for first_event_id in (first, second):
        await account.confirm(first_event_id, account.labels[1].id)
        await account.set_confirmation(first_event_id, activity=None)
    embedder = VectorEmbedder(basis(0))

    request = await account.propose(target, embedder)

    assert embedder.calls == []
    assert request.examples == ()
    assert (await account.proposal(target)).status == "ready"


@pytest.mark.asyncio
async def test_an_older_valid_confirmation_is_similar_when_the_latest_eight_are_invalid(
    account: FlowAccount,
) -> None:
    *candidates, target, _ = await account.record(
        *(app(index) for index in range(1, 10)), NEWS, OPAQUE
    )
    for minute, first_event_id in enumerate(candidates, start=1):
        await account.confirm(first_event_id, account.labels[1].id)
        await account.set_confirmation(
            first_event_id,
            activity=f"zzqv {minute}",
            updated_at=T + timedelta(minutes=minute),
        )
    # The latest eight no longer apply to their segments; c1 still does.
    for first_event_id in candidates[1:]:
        await account.set_confirmation(first_event_id, segment_version="stale")
    ids = await account.confirmation_ids()

    request = await account.propose(target, FailingEmbedder())

    assert ids_of(request.similar_examples) == [ids[candidates[0]]]
    assert request.recent_examples == ()
    assert (await account.proposal(target)).status == "ready"


@pytest.mark.asyncio
async def test_a_same_site_confirmed_between_the_snapshots_makes_it_seen(
    account: FlowAccount,
) -> None:
    candidate, earlier_news, _, target, _ = await account.record(
        app(1), NEWS, app(2), NEWS, OPAQUE
    )
    await account.confirm(candidate, account.labels[1].id)

    async def confirm_the_same_site() -> None:
        await account.confirm(earlier_news, account.labels[0].id)

    embedder = VectorEmbedder(basis(0), on_call=confirm_the_same_site)

    request = await account.propose(target, embedder)

    assert len(embedder.calls) == 1
    assert request.seen_app_or_site
    assert request.similar_examples == ()
    state = state_of(request)
    assert "similar_confirmed_examples" not in state
    assert state["same_app_or_site_label_counts"] == {account.labels[0].display_name: 1}
    assert (await account.proposal(target)).status == "ready"


@pytest.mark.asyncio
async def test_the_embedder_runs_outside_a_transaction_and_its_vector_is_kept(
    account: FlowAccount,
) -> None:
    candidate, first, _, second, _ = await account.record(
        app(1), NEWS, app(2), NEWS, OPAQUE
    )
    await account.confirm(candidate, account.labels[1].id)
    embedder = VectorEmbedder(basis(3))

    await account.propose(first, embedder)

    assert embedder.in_transaction == [False]
    stored = (await account.stored_embeddings())[summarize_context(NEWS)]
    assert list(stored.embedding) == basis(3)
    assert stored.model == GEMINI_EMBEDDING_MODEL

    request = await account.propose(second, embedder)

    assert len(embedder.calls) == 1
    ids = await account.confirmation_ids()
    assert ids_of(request.similar_examples) == [ids[candidate]]

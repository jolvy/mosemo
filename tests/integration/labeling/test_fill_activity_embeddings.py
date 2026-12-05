"""Filling missing activity embeddings with the embedder port double (#481
AC-2, AC-3).

The rows are committed, because the use case opens its own transactions. The
confirmations are dated far in the future so they come first among the
missing activity contexts whatever other tests left in the database.
"""

import logging
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.identity.bootstrap import (
    create_account_directory,
    create_device_directory,
)
from mosemo.identity.infrastructure.tables import accounts
from mosemo.labeling.application import embeddings
from mosemo.labeling.application.embeddings import FillActivityEmbeddings
from mosemo.labeling.bootstrap import Labeling, label_proposal_run
from mosemo.labeling.domain.embeddings import ActivityEmbeddingError
from mosemo.labeling.domain.suggestions import SuggestionInput, SuggestionResult
from mosemo.labeling.infrastructure.embeddings import ActivityEmbeddingStore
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
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.domain.timezones import Timezone
from tests.support.clock import FakeClock
from tests.support.identity import delete_accounts
from tests.support.labeling import FailingEmbedder
from tests.support.purge import add_records, new_account, new_device

FUTURE = datetime(2999, 1, 1, tzinfo=UTC)


def vector(seed: int) -> list[float]:
    """768 values that float32 and their text form hold exactly."""
    return [((seed + index) % 64) / 8 - 4 for index in range(768)]


class RecordingEmbedder:
    """The `ActivityEmbedder` double: records each call, and whether the
    observed session had a transaction open, then answers or fails."""

    def __init__(
        self, *, session: AsyncSession | None = None, fail: bool = False
    ) -> None:
        self.session = session
        self.fail = fail
        self.calls: list[list[str]] = []
        self.in_transaction: list[bool] = []

    async def embed(self, activities: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(activities))
        if self.session is not None:
            self.in_transaction.append(self.session.in_transaction())
        if self.fail:
            raise ActivityEmbeddingError("Gemini answered HTTP 429")
        return [vector(len(activity)) for activity in activities]


def fill(embedder: RecordingEmbedder) -> FillActivityEmbeddings:
    return FillActivityEmbeddings(
        accounts=create_account_directory(),
        embeddings=ActivityEmbeddingStore(),
        embedder=embedder,
        dispatcher=EventDispatcher(),
    )


@pytest_asyncio.fixture
async def session_factory(
    integration_database_url: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(integration_database_url)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def account_ids(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[list[UUID]]:
    """Accounts the test creates; deleted with everything they own at the end."""
    created: list[UUID] = []
    yield created
    async with session_factory() as session:
        await session.execute(delete_accounts(*created))
        await session.commit()


async def new_confirmed_account(
    session_factory: async_sessionmaker[AsyncSession],
    activities: list[str],
    *,
    minutes_from: int = 0,
) -> UUID:
    """A committed account with one confirmation per activity, the later ones
    updated later, starting `minutes_from` minutes after `FUTURE`."""
    async with session_factory() as session:
        account_id = await new_account(session)
        device_id = await new_device(session, account_id)
        event_ids = await add_records(session, device_id, len(activities))
        await session.execute(
            insert(activity_label_confirmations),
            [
                {
                    "id": uuid4(),
                    "account_id": account_id,
                    "first_event_id": event_id,
                    "segment_version": "v1",
                    "label_id": None,
                    "confirmed_at": FUTURE,
                    "updated_at": FUTURE + timedelta(minutes=minutes_from + minute),
                    "activity": activity,
                }
                for minute, (event_id, activity) in enumerate(
                    zip(event_ids, activities, strict=True)
                )
            ],
        )
        await session.commit()
    return account_id


async def stored(
    session_factory: async_sessionmaker[AsyncSession], account_id: UUID
) -> dict[str, tuple[list[float], str]]:
    async with session_factory() as session:
        rows = await session.execute(
            select(
                label_activity_embeddings.c.activity,
                label_activity_embeddings.c.embedding,
                label_activity_embeddings.c.model,
            ).where(label_activity_embeddings.c.account_id == account_id)
        )
        return {
            activity: ([float(value) for value in embedding], model)
            for activity, embedding, model in rows.all()
        }


async def drain(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Fill every missing embedding other tests may have left behind."""
    async with session_factory() as session:
        while await fill(RecordingEmbedder()).execute(session):
            pass


@pytest.mark.asyncio
async def test_the_latest_hundred_missing_are_embedded_in_one_call_and_stored(
    session_factory: async_sessionmaker[AsyncSession], account_ids: list[UUID]
) -> None:
    activities = [f"활동 {index}" for index in range(101)]
    account_id = await new_confirmed_account(session_factory, activities)
    account_ids.append(account_id)
    embedder = RecordingEmbedder()

    async with session_factory() as session:
        filled = await fill(embedder).execute(session)

    assert filled == 100
    (call,) = embedder.calls
    assert call == activities[:0:-1]
    rows = await stored(session_factory, account_id)
    assert set(rows) == set(activities[1:])
    assert rows["활동 7"] == (vector(len("활동 7")), "gemini-embedding-001")


@pytest.mark.asyncio
async def test_nothing_missing_calls_no_embedder(
    session_factory: async_sessionmaker[AsyncSession], account_ids: list[UUID]
) -> None:
    account_ids.append(await new_confirmed_account(session_factory, ["회의"]))
    await drain(session_factory)
    embedder = RecordingEmbedder()

    async with session_factory() as session:
        filled = await fill(embedder).execute(session)

    assert filled == 0
    assert embedder.calls == []


@pytest.mark.asyncio
async def test_accounts_asked_to_be_deleted_are_left_out_before_the_limit(
    session_factory: async_sessionmaker[AsyncSession], account_ids: list[UUID]
) -> None:
    kept_id = await new_confirmed_account(session_factory, ["코드 작성", "메일"])
    account_ids.append(kept_id)
    # Confirmed later than the kept account's, more than the limit of them.
    deleted_id = await new_confirmed_account(
        session_factory, [f"삭제 {index}" for index in range(101)], minutes_from=10
    )
    account_ids.append(deleted_id)
    async with session_factory() as session:
        await session.execute(
            update(accounts).where(accounts.c.id == deleted_id).values(deleted_at=T)
        )
        await session.commit()
    embedder = RecordingEmbedder()

    async with session_factory() as session:
        await fill(embedder).execute(session)

    (call,) = embedder.calls
    assert call[:2] == ["메일", "코드 작성"]
    assert not any(activity.startswith("삭제") for activity in call)
    assert set(await stored(session_factory, kept_id)) == {"코드 작성", "메일"}
    assert await stored(session_factory, deleted_id) == {}


@pytest.mark.asyncio
async def test_the_embedder_runs_outside_any_transaction(
    session_factory: async_sessionmaker[AsyncSession], account_ids: list[UUID]
) -> None:
    """AC-2."""
    account_ids.append(await new_confirmed_account(session_factory, ["회의"]))

    async with session_factory() as session:
        embedder = RecordingEmbedder(session=session)
        await fill(embedder).execute(session)

    assert embedder.in_transaction == [False]


class Suggester:
    def __init__(self, label_id: UUID) -> None:
        self.label_id = label_id

    async def suggest(self, request: SuggestionInput) -> SuggestionResult:
        return SuggestionResult(
            label_id=self.label_id,
            provider="typesafe",
            model="jev-1.14.0",
            prompt_version="v3",
            input_tokens=10,
            output_tokens=1,
            confidence=0.9,
        )


T = datetime(2026, 9, 14, tzinfo=UTC)
EDITOR: dict[str, object] = {
    "kind": "detailed",
    "app": {
        "bundleId": {"status": "absent"},
        "name": {"status": "captured", "value": "Editor"},
    },
    "window": {"status": "absent"},
    "web": {"kind": "not_applicable"},
}


def observation(
    device_id: UUID, sequence: int, seconds: int, context: dict[str, object]
) -> ActivityRecord:
    return ActivityRecord(
        event_id=uuid4(),
        device_id=device_id,
        sequence=sequence,
        record_type=RecordType.ACTIVITY_OBSERVATION,
        observed_at=T + timedelta(seconds=seconds),
        timezone_id=Timezone.ASIA_SEOUL,
        utc_offset_minutes=540,
        payload={"context": context},
    )


@pytest.mark.asyncio
async def test_a_failed_fill_stores_nothing_and_the_sweep_still_proposes(
    session_factory: async_sessionmaker[AsyncSession],
    account_ids: list[UUID],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Alembic's logging setup, run by the database fixture, disables loggers
    # that already exist.
    monkeypatch.setattr(embeddings.logger, "disabled", False)
    caplog.set_level(logging.WARNING, logger="mosemo.labeling")
    confirmed_id = await new_confirmed_account(session_factory, ["회의", "메일"])
    account_ids.append(confirmed_id)
    # A separate account with closed segments for the sweep to propose.
    async with session_factory() as session:
        account_id = await new_account(session)
        device_id = await new_device(session, account_id)
        labels = default_labels(account_id)
        LabelRepository().add_all(session, labels)
        await session.commit()
    account_ids.append(account_id)
    records = [
        observation(device_id, 1, 0, EDITOR),
        observation(device_id, 2, 10, EDITOR),
        observation(device_id, 3, 20, {"kind": "opaque"}),
    ]
    record = RecordActivity(
        accounts=create_account_directory(),
        devices=create_device_directory(),
        dispatcher=EventDispatcher(),
        clock=FakeClock(T + timedelta(seconds=35)),
    )
    async with session_factory() as session:
        for item in records:
            await record.execute(session, account_id=account_id, record=item)
        await session.commit()
    labeling = Labeling(
        accounts=create_account_directory(),
        labels=create_label_catalog(),
        timeline=create_observation_timeline(),
        dispatcher=EventDispatcher(),
        clock=FakeClock(T + timedelta(hours=1)),
    )
    embedder = RecordingEmbedder(fail=True)
    run = label_proposal_run(
        session_factory,
        fill=fill(embedder).execute,
        sweep=labeling.label_proposals(
            Suggester(labels[0].id), FailingEmbedder()
        ).sweep_label_proposals.execute,
    )

    await run()

    assert len(embedder.calls) == 1
    assert "activity embedding fill failed: Gemini answered HTTP 429" in caplog.text
    assert await stored(session_factory, confirmed_id) == {}
    async with session_factory() as session:
        proposal = (
            await session.execute(
                select(
                    activity_label_proposals.c.status,
                    activity_label_proposals.c.suggested_label_id,
                ).where(
                    activity_label_proposals.c.account_id == account_id,
                    activity_label_proposals.c.first_event_id == records[0].event_id,
                )
            )
        ).one()
    assert tuple(proposal) == ("ready", labels[0].id)


class WrongSizeEmbedder(RecordingEmbedder):
    """Answers vectors the 768-dimension column refuses."""

    async def embed(self, activities: Sequence[str]) -> list[list[float]]:
        await super().embed(activities)
        return [[1.0, 2.0, 3.0] for _ in activities]


@pytest.mark.asyncio
async def test_a_failed_save_is_logged_and_stores_nothing(
    session_factory: async_sessionmaker[AsyncSession],
    account_ids: list[UUID],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Alembic's logging setup, run by the database fixture, disables loggers
    # that already exist.
    monkeypatch.setattr(embeddings.logger, "disabled", False)
    account_id = await new_confirmed_account(session_factory, ["회의"])
    account_ids.append(account_id)
    caplog.set_level(logging.WARNING, logger="mosemo.labeling")
    embedder = WrongSizeEmbedder()

    async with session_factory() as session:
        filled = await fill(embedder).execute(session)
        assert not session.in_transaction()

    assert filled == 0
    assert len(embedder.calls) == 1
    assert await stored(session_factory, account_id) == {}
    assert "activity embedding fill failed" in caplog.text

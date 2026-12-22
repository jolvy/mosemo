"""The label proposal sweep within the shared model call limits (#536): it
waits for room, puts calls off without counting an attempt, and never calls
the model while Redis cannot be used."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.identity.bootstrap import create_account_directory, create_device_directory
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.devices import Device
from mosemo.labeling.application.confirmations import LabelSelection
from mosemo.labeling.bootstrap import Labeling, LabelProposals
from mosemo.labeling.domain.suggestions import SuggestionInput, SuggestionResult
from mosemo.labeling.infrastructure.model_call_limits import (
    ModelRateLimit,
    RedisModelCallLimiter,
)
from mosemo.labeling.infrastructure.tables import activity_label_proposals
from mosemo.labels.bootstrap import create_label_catalog
from mosemo.labels.domain.labels import Label, default_labels
from mosemo.labels.infrastructure.labels import LabelRepository
from mosemo.observation.application.activities import RecordActivity
from mosemo.observation.bootstrap import create_observation_timeline
from mosemo.observation.domain.activities import ActivityRecord, RecordType
from mosemo.platform.redis.client import create_redis_client
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.domain.timezones import Timezone
from tests.support.clock import FakeClock
from tests.support.identity import delete_accounts
from tests.support.labeling import FailingEmbedder

T = datetime(2026, 9, 14, tzinfo=UTC)
LATER = T + timedelta(hours=1)
CLOSED_PORT_URL = "redis://127.0.0.1:1/0"


def context(name: str) -> dict[str, object]:
    return {
        "kind": "detailed",
        "app": {
            "bundleId": {"status": "absent"},
            "name": {"status": "captured", "value": name},
        },
        "window": {"status": "absent"},
        "web": {"kind": "not_applicable"},
    }


class TimedSuggester:
    """Answers the first label and notes when each call started."""

    def __init__(
        self, label_id: UUID, *, during: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        self.label_id = label_id
        self.during = during
        self.started: list[float] = []

    async def suggest(self, request: SuggestionInput) -> SuggestionResult:
        self.started.append(perf_counter())
        if self.during is not None:
            await self.during()
        return SuggestionResult(
            label_id=self.label_id,
            provider="test",
            model="fixed",
            prompt_version="v3",
            input_tokens=600,
            output_tokens=2,
            confidence=0.9,
        )


class LimitedAccount:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        account: Account,
        device: Device,
        labels: list[Label],
    ) -> None:
        self.session_factory = session_factory
        self.id = account.id
        self.device_id = device.id
        self.labels = labels
        self.sequence = 0

    async def record(self, *names: str) -> list[UUID]:
        """One observation per name, ten seconds apart, closed by an opaque one;
        returns the first event of each segment."""
        contexts = [context(name) for name in names] + [{"kind": "opaque"}]
        records = []
        for index, item in enumerate(contexts):
            self.sequence += 1
            records.append(
                ActivityRecord(
                    event_id=uuid4(),
                    device_id=self.device_id,
                    sequence=self.sequence,
                    record_type=RecordType.ACTIVITY_OBSERVATION,
                    observed_at=T + timedelta(seconds=10 * self.sequence + index),
                    timezone_id=Timezone.ASIA_SEOUL,
                    utc_offset_minutes=540,
                    payload={"context": item},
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
        return [item.event_id for item in records[:-1]]

    def labeling(self) -> Labeling:
        return Labeling(
            accounts=create_account_directory(),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
            dispatcher=EventDispatcher(),
            clock=FakeClock(LATER),
        )

    def proposals(
        self, suggester: TimedSuggester, limiter: RedisModelCallLimiter
    ) -> LabelProposals:
        return self.labeling().label_proposals(
            suggester, FailingEmbedder(), limiter=limiter
        )

    async def sweep(
        self, suggester: TimedSuggester, limiter: RedisModelCallLimiter
    ) -> None:
        async with self.session_factory() as session:
            await self.proposals(suggester, limiter).sweep_label_proposals.execute(
                session
            )

    async def confirm(self, first_event_id: UUID, label_id: UUID) -> None:
        async with self.session_factory() as session:
            segment = await create_observation_timeline().find_by_first_event(
                session, account_id=self.id, first_event_id=first_event_id, now=LATER
            )
        assert segment is not None
        assert segment.version is not None
        async with self.session_factory() as session:
            await self.labeling().confirm_segment_label.execute(
                session,
                account_id=self.id,
                selection=LabelSelection(segment.id, segment.version, label_id),
            )

    async def proposal_rows(self) -> dict[UUID, Any]:
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    select(activity_label_proposals).where(
                        activity_label_proposals.c.account_id == self.id
                    )
                )
            ).all()
        return {row.first_event_id: row for row in rows}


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
) -> AsyncIterator[LimitedAccount]:
    async with session_factory() as session:
        stored = Account(
            provider=AccountProvider.KAKAO, provider_subject=f"limited-{uuid4()}"
        )
        session.add(stored)
        await session.flush()
        device = Device(account_id=stored.id, idempotency_key=uuid4())
        session.add(device)
        labels = default_labels(stored.id)
        LabelRepository().add_all(session, labels)
        await session.commit()
    try:
        yield LimitedAccount(session_factory, stored, device, labels)
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(stored.id))
            await session.commit()


def limiter(
    client: Redis,
    *,
    requests: int = 1,
    window: timedelta = timedelta(seconds=3),
    max_wait: timedelta = timedelta(0),
) -> RedisModelCallLimiter:
    return RedisModelCallLimiter(
        client,
        model="test-model",
        limit=ModelRateLimit(requests=requests, input_tokens=40_000),
        window=window,
        max_wait=max_wait,
    )


@pytest.mark.asyncio
async def test_a_full_window_is_waited_out_within_the_run(
    account: LimitedAccount, integration_redis: Redis
) -> None:
    """TC-3 (a) (AC-2): the wait is not part of the model latency."""
    first, second = await account.record("Editor", "Mail")
    suggester = TimedSuggester(account.labels[0].id)

    await account.sweep(
        suggester, limiter(integration_redis, max_wait=timedelta(seconds=5))
    )

    rows = await account.proposal_rows()
    assert [rows[first].status, rows[second].status] == ["ready", "ready"]
    assert suggester.started[1] - suggester.started[0] >= 2.5
    assert rows[first].latency_ms < 500
    assert rows[second].latency_ms < 500


@pytest.mark.asyncio
async def test_a_wait_past_the_bound_puts_the_call_off_without_an_attempt(
    account: LimitedAccount, integration_redis: Redis
) -> None:
    """TC-3 (b) (AC-2)."""
    first_event_ids = await account.record("Editor", "Mail")
    suggester = TimedSuggester(account.labels[0].id)

    await account.sweep(suggester, limiter(integration_redis))

    rows = await account.proposal_rows()
    assert len(suggester.started) == 1
    (ready,) = [key for key in first_event_ids if rows[key].status == "ready"]
    (put_off,) = [key for key in first_event_ids if key != ready]
    assert rows[put_off].status == "processing"
    assert rows[put_off].attempt_count == 0
    assert rows[put_off].lease_token is None

    await asyncio.sleep(3)
    await account.sweep(suggester, limiter(integration_redis))

    rows = await account.proposal_rows()
    assert rows[put_off].status == "ready"
    assert rows[put_off].attempt_count == 1
    assert len(suggester.started) == 2


@pytest.mark.asyncio
async def test_an_unreachable_redis_calls_no_model_and_counts_no_attempt(
    account: LimitedAccount, integration_redis: Redis
) -> None:
    """TC-4 (AC-3): the run ends quietly, then recovers once Redis is back."""
    first_event_ids = await account.record("Editor", "Mail")
    suggester = TimedSuggester(account.labels[0].id)
    unreachable = create_redis_client(CLOSED_PORT_URL)
    try:
        for _ in range(4):
            await account.sweep(suggester, limiter(unreachable))
    finally:
        await unreachable.aclose()

    rows = await account.proposal_rows()
    assert suggester.started == []
    assert [row.attempt_count for row in rows.values()] == [0]
    assert [row.lease_token for row in rows.values()] == [None]
    assert len(set(first_event_ids) - set(rows)) == 1

    await account.sweep(suggester, limiter(integration_redis, requests=2))

    rows = await account.proposal_rows()
    assert [rows[key].status for key in first_event_ids] == ["ready", "ready"]


@pytest.mark.asyncio
async def test_a_full_redis_calls_no_model_and_counts_no_attempt(
    account: LimitedAccount, integration_redis: Redis
) -> None:
    """TC-4 (AC-3): `noeviction` refuses the reservation's write when full."""
    first_event_ids = await account.record("Editor")
    suggester = TimedSuggester(account.labels[0].id)
    await integration_redis.config_set("maxmemory", 1)
    try:
        await account.sweep(suggester, limiter(integration_redis))
    finally:
        await integration_redis.config_set("maxmemory", 0)

    rows = await account.proposal_rows()
    assert suggester.started == []
    assert rows[first_event_ids[0]].attempt_count == 0

    await account.sweep(suggester, limiter(integration_redis))

    rows = await account.proposal_rows()
    assert rows[first_event_ids[0]].status == "ready"


@pytest.mark.asyncio
async def test_a_failed_usage_record_still_saves_the_proposal(
    account: LimitedAccount, integration_redis: Redis
) -> None:
    """TC-4 (AC-3): Redis fills up between the reservation and the record."""
    (first_event_id,) = await account.record("Editor")

    async def fill_redis() -> None:
        await integration_redis.config_set("maxmemory", 1)

    suggester = TimedSuggester(account.labels[0].id, during=fill_redis)
    try:
        await account.sweep(suggester, limiter(integration_redis))
    finally:
        await integration_redis.config_set("maxmemory", 0)

    rows = await account.proposal_rows()
    assert len(suggester.started) == 1
    assert rows[first_event_id].status == "ready"
    assert rows[first_event_id].input_tokens == 600
    # The reservation's 1,000 tokens stay counted.
    (member,) = await integration_redis.zrange(
        "mosemo:model-rate-limit:test-model", 0, -1
    )
    assert isinstance(member, bytes)
    assert member.endswith(b":1000")


@pytest.mark.asyncio
async def test_a_copied_repeated_selection_does_not_use_the_limits(
    account: LimitedAccount,
) -> None:
    """A copy (`basis=copy`) calls no model, so Redis is never asked."""
    notes = (
        await account.record("Notes", "Mail", "Notes", "Mail", "Notes", "Mail", "Notes")
    )[::2]
    label_id = account.labels[1].id
    for first_event_id in notes[:3]:
        await account.confirm(first_event_id, label_id)
    suggester = TimedSuggester(account.labels[0].id)
    unreachable = create_redis_client(CLOSED_PORT_URL)
    try:
        async with account.session_factory() as session:
            assert await account.proposals(
                suggester, limiter(unreachable)
            ).propose_label.execute(
                session, account_id=account.id, first_event_id=notes[3]
            )
    finally:
        await unreachable.aclose()

    row = (await account.proposal_rows())[notes[3]]
    assert suggester.started == []
    assert (row.status, row.basis, row.suggested_label_id) == (
        "ready",
        "copy",
        label_id,
    )

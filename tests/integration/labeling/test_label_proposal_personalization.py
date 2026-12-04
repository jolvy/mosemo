"""The proposal flow with the suggester port double: input examples and the
stored probability of the answer (#455)."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.identity.bootstrap import create_account_directory, create_device_directory
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.devices import Device
from mosemo.labeling.domain.suggestions import SuggestionInput, SuggestionResult
from mosemo.labeling.infrastructure.tables import activity_label_proposals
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
from tests.support.labeling import ProposalProcessor

T = datetime(2026, 9, 14, tzinfo=UTC)


class RecordingSuggester:
    def __init__(self, label_id: UUID, confidence: float) -> None:
        self.label_id = label_id
        self.confidence = confidence
        self.inputs: list[SuggestionInput] = []

    async def suggest(self, request: SuggestionInput) -> SuggestionResult:
        self.inputs.append(request)
        return SuggestionResult(
            label_id=self.label_id,
            provider="typesafe",
            model="jev-1.14.0",
            prompt_version="v2",
            input_tokens=2000,
            output_tokens=3,
            confidence=self.confidence,
        )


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


EDITOR: dict[str, object] = {
    "kind": "detailed",
    "app": {
        "bundleId": {"status": "absent"},
        "name": {"status": "captured", "value": "Editor"},
    },
    "window": {"status": "absent"},
    "web": {"kind": "not_applicable"},
}


@pytest_asyncio.fixture
async def session_factory(
    integration_database_url: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(integration_database_url)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.mark.asyncio
async def test_an_account_without_confirmations_gets_a_ready_proposal_with_its_probability(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """AC-2019 (T4 share): no examples go in and the proposal still becomes ready."""
    async with session_factory() as session:
        account = Account(
            provider=AccountProvider.KAKAO, provider_subject=f"personal-{uuid4()}"
        )
        session.add(account)
        await session.flush()
        device = Device(account_id=account.id, idempotency_key=uuid4())
        session.add(device)
        labels = default_labels(account.id)
        LabelRepository().add_all(session, labels)
        await session.commit()
    try:
        records = [
            observation(device.id, 1, 0, EDITOR),
            observation(device.id, 2, 10, EDITOR),
            observation(device.id, 3, 20, {"kind": "opaque"}),
        ]
        record = RecordActivity(
            accounts=create_account_directory(),
            devices=create_device_directory(),
            dispatcher=EventDispatcher(),
            clock=FakeClock(T + timedelta(seconds=35)),
        )
        async with session_factory() as session:
            for item in records:
                await record.execute(session, account_id=account.id, record=item)
            await session.commit()

        suggester = RecordingSuggester(labels[0].id, 0.91)
        processor = ProposalProcessor(
            session_factory,
            suggester=suggester,
            clock=FakeClock(T + timedelta(hours=1)),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )

        assert await processor.process_candidate(account.id, records[0].event_id)

        (request,) = suggester.inputs
        assert request.examples == ()
        assert {label.label_id for label in request.labels} == {
            label.id for label in labels
        }
        async with session_factory() as session:
            row = (
                await session.execute(
                    select(activity_label_proposals).where(
                        activity_label_proposals.c.account_id == account.id
                    )
                )
            ).one()
        assert row.status == "ready"
        assert row.suggested_label_id == labels[0].id
        assert row.confidence == 0.91
        assert (row.provider, row.model, row.prompt_version) == (
            "typesafe",
            "jev-1.14.0",
            "v2",
        )
        assert row.retrieved_example_ids == []
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account.id))
            await session.commit()

"""The proposal flow with the suggester port double: input examples and the
stored probability of the answer (#455), and the confirmations' activity
context, app or site and preceding activities in the `v3` input (#456)."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.identity.bootstrap import create_account_directory, create_device_directory
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.devices import Device
from mosemo.labeling.application.confirmations import LabelSelection
from mosemo.labeling.application.proposals import summarize_context
from mosemo.labeling.bootstrap import Labeling
from mosemo.labeling.domain.suggestions import SuggestionInput, SuggestionResult
from mosemo.labeling.infrastructure.suggestions import JevLabelSuggester
from mosemo.labeling.infrastructure.tables import (
    activity_label_confirmations,
    activity_label_proposals,
)
from mosemo.labels.bootstrap import create_label_catalog
from mosemo.labels.domain.labels import default_labels
from mosemo.labels.infrastructure.labels import LabelRepository
from mosemo.labels.infrastructure.tables import labels as label_table
from mosemo.observation.application.activities import RecordActivity
from mosemo.observation.bootstrap import create_observation_timeline
from mosemo.observation.domain.activities import ActivityRecord, RecordType
from mosemo.observation.public import ObservedSegment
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
            prompt_version="v3",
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
            "v3",
        )
        assert row.retrieved_example_ids == []
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account.id))
            await session.commit()


ABSENT: dict[str, object] = {"status": "absent"}
OPAQUE: dict[str, object] = {"kind": "opaque"}


def captured(value: str | None) -> dict[str, object]:
    return ABSENT if value is None else {"status": "captured", "value": value}


def detailed(
    *,
    bundle_id: str | None,
    name: str | None,
    title: str | None,
    url: str | None = None,
) -> dict[str, object]:
    return {
        "kind": "detailed",
        "app": {"bundleId": captured(bundle_id), "name": captured(name)},
        "window": (
            ABSENT
            if title is None
            else {"status": "captured", "title": captured(title)}
        ),
        "web": (
            {"kind": "not_applicable"}
            if url is None
            else {"kind": "browser", "tabTitle": ABSENT, "url": captured(url)}
        ),
    }


LATER = T + timedelta(hours=1)
NOTES = detailed(bundle_id="com.example.editor", name="Editor", title="notes")
TODO = detailed(bundle_id="com.example.editor", name="Editor", title="todo")
PLAN = detailed(bundle_id="com.example.editor", name=None, title="plan")
MAIL = detailed(bundle_id="com.example.mail", name="Mail", title=None)
NEWS = detailed(
    bundle_id="com.example.browser",
    name="Browser",
    title="news",
    url="https://news.example.org/today",
)


class PersonalAccount:
    """An account with the default labels and one device, recorded as segments."""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], account: Account
    ) -> None:
        self.session_factory = session_factory
        self.id = account.id
        self.device_id: UUID
        self.labels: list = []
        self.sequence = 0

    @classmethod
    async def create(
        cls, session_factory: async_sessionmaker[AsyncSession]
    ) -> PersonalAccount:
        async with session_factory() as session:
            account = Account(
                provider=AccountProvider.KAKAO, provider_subject=f"personal-{uuid4()}"
            )
            session.add(account)
            await session.flush()
            device = Device(account_id=account.id, idempotency_key=uuid4())
            session.add(device)
            created = cls(session_factory, account)
            created.device_id = device.id
            created.labels = default_labels(account.id)
            LabelRepository().add_all(session, created.labels)
            await session.commit()
        return created

    async def record(self, *contexts: tuple[int, dict[str, object]]) -> list[UUID]:
        """Record `(seconds, context)` observations; return their event IDs."""
        records = []
        for seconds, context in contexts:
            self.sequence += 1
            records.append(observation(self.device_id, self.sequence, seconds, context))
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

    async def segment(self, first_event_id: UUID) -> ObservedSegment:
        async with self.session_factory() as session:
            segment = await create_observation_timeline().find_by_first_event(
                session, account_id=self.id, first_event_id=first_event_id, now=LATER
            )
        assert segment is not None
        return segment

    def labeling(self, now: datetime = LATER) -> Labeling:
        return Labeling(
            accounts=create_account_directory(),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
            dispatcher=EventDispatcher(),
            clock=FakeClock(now),
        )

    async def confirm(
        self, first_event_id: UUID, label_id: UUID | None, *, now: datetime = LATER
    ) -> None:
        segment = await self.segment(first_event_id)
        assert segment.version is not None
        async with self.session_factory() as session:
            await self.labeling(now).confirm_segment_label.execute(
                session,
                account_id=self.id,
                selection=LabelSelection(segment.id, segment.version, label_id),
            )

    async def confirmations(self) -> dict[UUID, Any]:
        """The account's confirmation rows by first event ID."""
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    select(activity_label_confirmations).where(
                        activity_label_confirmations.c.account_id == self.id
                    )
                )
            ).all()
        return {row.first_event_id: row for row in rows}

    async def execute(self, statement: Any) -> None:
        async with self.session_factory() as session:
            await session.execute(statement)
            await session.commit()

    async def order_updates(self, first_event_ids: list[UUID]) -> None:
        """Make the confirmations' `updated_at` follow the given order."""
        for minute, first_event_id in enumerate(first_event_ids):
            await self.execute(
                update(activity_label_confirmations)
                .where(
                    activity_label_confirmations.c.account_id == self.id,
                    activity_label_confirmations.c.first_event_id == first_event_id,
                )
                .values(updated_at=T + timedelta(minutes=10 + minute))
            )

    async def propose(self, first_event_id: UUID) -> SuggestionInput:
        suggester = RecordingSuggester(self.labels[0].id, 0.8)
        processor = ProposalProcessor(
            self.session_factory,
            suggester=suggester,
            clock=FakeClock(LATER),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await processor.process_candidate(self.id, first_event_id)
        (request,) = suggester.inputs
        return request

    async def proposal(self) -> Any:
        async with self.session_factory() as session:
            return (
                await session.execute(
                    select(activity_label_proposals).where(
                        activity_label_proposals.c.account_id == self.id
                    )
                )
            ).one()

    async def delete(self) -> None:
        await self.execute(delete_accounts(self.id))


@pytest_asyncio.fixture
async def account(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[PersonalAccount]:
    created = await PersonalAccount.create(session_factory)
    yield created
    await created.delete()


def state_of(request: SuggestionInput) -> dict[str, Any]:
    """The `state` the Jev adapter sends for this input."""
    return cast(
        dict[str, Any],
        JevLabelSuggester.body(request, unclassified="미분류")["state"],
    )


@pytest.mark.asyncio
async def test_single_batch_and_changed_version_confirmations_record_that_version(
    account: PersonalAccount,
) -> None:
    """AC-10: the row holds the activity context and app or site it applies to."""
    single, batch, _ = await account.record((0, NOTES), (30, NEWS), (60, OPAQUE))
    study = account.labels[0].id

    await account.confirm(single, study)
    news = await account.segment(batch)
    assert news.version is not None
    async with account.session_factory() as session:
        await account.labeling().confirm_segment_labels.execute(
            session,
            account_id=account.id,
            selections=[LabelSelection(news.id, news.version, None)],
        )

    rows = await account.confirmations()
    assert (rows[single].activity, rows[single].place) == (
        summarize_context(NOTES),
        "com.example.editor",
    )
    assert (rows[batch].activity, rows[batch].place) == (
        summarize_context(NEWS),
        "news.example.org",
    )

    # Values from another version, then a late observation changes the version.
    await account.execute(
        update(activity_label_confirmations)
        .where(activity_label_confirmations.c.first_event_id == single)
        .values(activity="old", place="old")
    )
    old_version = rows[single].segment_version
    await account.record((15, MAIL))
    await account.confirm(single, study, now=LATER + timedelta(minutes=1))

    row = (await account.confirmations())[single]
    assert row.segment_version != old_version
    assert row.segment_version == (await account.segment(single)).version
    assert (row.activity, row.place) == (
        summarize_context(NOTES),
        "com.example.editor",
    )


@pytest.mark.asyncio
async def test_a_confirmation_without_its_activity_is_not_an_example(
    account: PersonalAccount,
) -> None:
    """AC-10: a row stored before the activity was recorded is left out."""
    recorded, missing, target, _ = await account.record(
        (0, MAIL), (10, TODO), (20, NOTES), (30, OPAQUE)
    )
    await account.confirm(recorded, account.labels[0].id)
    await account.confirm(missing, account.labels[1].id)
    await account.order_updates([recorded, missing])
    await account.execute(
        update(activity_label_confirmations)
        .where(activity_label_confirmations.c.first_event_id == missing)
        .values(activity=None, place=None)
    )
    rows = await account.confirmations()

    request = await account.propose(target)

    assert not request.seen_app_or_site
    assert [example.confirmation_id for example in request.examples] == [
        rows[recorded].id
    ]


@pytest.mark.asyncio
async def test_a_seen_app_or_site_gets_related_examples_counts_and_preceding(
    account: PersonalAccount,
) -> None:
    """AC-2020, R3, R10: valid same-activity and same-app confirmations with
    their counts, recent ones and preceding activities, in contract order."""
    study, work, archived = (label.id for label in account.labels[:3])
    (
        notes_study,
        mail_work,
        todo_work,
        notes_work,
        plan_stale,
        notes_archived,
        mail_unclassified,
        _,
        _,
        target,
        _,
    ) = await account.record(
        (0, NOTES),
        (10, MAIL),
        (20, TODO),
        (30, NOTES),
        (40, PLAN),
        (50, NOTES),
        (60, MAIL),
        (70, OPAQUE),
        (80, TODO),
        (90, NOTES),
        (100, OPAQUE),
    )
    for first_event_id, label_id in (
        (notes_study, study),
        (mail_work, work),
        (todo_work, work),
        (notes_work, work),
        (plan_stale, study),
        (notes_archived, archived),
        (mail_unclassified, None),
    ):
        await account.confirm(first_event_id, label_id)
    await account.order_updates(
        [
            notes_study,
            mail_work,
            todo_work,
            notes_work,
            plan_stale,
            notes_archived,
            mail_unclassified,
        ]
    )
    await account.execute(
        update(activity_label_confirmations)
        .where(activity_label_confirmations.c.first_event_id == plan_stale)
        .values(segment_version="0" * 64)
    )
    await account.execute(
        update(label_table)
        .where(label_table.c.id == archived)
        .values(archived_at=T + timedelta(minutes=5))
    )
    rows = await account.confirmations()

    request = await account.propose(target)

    names = {label.id: label.display_name for label in account.labels}
    assert request.seen_app_or_site
    assert [example.confirmation_id for example in request.related_examples] == [
        rows[notes_work].id,
        rows[notes_study].id,
        rows[todo_work].id,
    ]
    assert [example.confirmation_id for example in request.recent_examples] == [
        rows[mail_unclassified].id,
        rows[mail_work].id,
    ]
    state = state_of(request)
    assert list(state) == [
        "labels",
        "same_activity_label_counts",
        "same_app_or_site_label_counts",
        "related_confirmed_examples",
        "recent_confirmed_examples",
        "preceding_activities",
        "activity",
    ]
    # One each; STUDY's only confirmation is the older one.
    assert list(state["same_activity_label_counts"].items()) == [
        (names[study], 1),
        (names[work], 1),
    ]
    assert list(state["same_app_or_site_label_counts"].items()) == [
        (names[work], 2),
        (names[study], 1),
    ]
    assert state["related_confirmed_examples"] == [
        {
            "preceding_activities": [
                {"app": "Editor", "title": "notes"},
                {"app": "Mail", "title": None},
                {"app": "Editor", "title": "todo"},
            ],
            "activity": summarize_context(NOTES),
            "label": names[work],
        },
        {"activity": summarize_context(NOTES), "label": names[study]},
        {
            "preceding_activities": [
                {"app": "Editor", "title": "notes"},
                {"app": "Mail", "title": None},
            ],
            "activity": summarize_context(TODO),
            "label": names[work],
        },
    ]
    assert [item["activity"] for item in state["recent_confirmed_examples"]] == [
        summarize_context(MAIL),
        summarize_context(MAIL),
    ]
    # The opaque segment and the fifth closed detailed one are left out.
    assert state["preceding_activities"] == [
        {"app": None, "title": "plan"},
        {"app": "Editor", "title": "notes"},
        {"app": "Mail", "title": None},
        {"app": "Editor", "title": "todo"},
    ]
    assert state["activity"] == summarize_context(NOTES)
    proposal = await account.proposal()
    assert proposal.status == "ready"
    assert proposal.retrieved_example_ids == [
        str(example.confirmation_id) for example in request.examples
    ]


@pytest.mark.asyncio
async def test_an_unseen_app_or_site_gets_recent_examples_and_preceding_only(
    account: PersonalAccount,
) -> None:
    """AC-2020: no similar examples before T7, and the proposal is ready."""
    first, second, third, target, _ = await account.record(
        (0, NOTES), (10, MAIL), (20, TODO), (30, NEWS), (40, OPAQUE)
    )
    for first_event_id in (first, second, third):
        await account.confirm(first_event_id, account.labels[1].id)
    await account.order_updates([first, second, third])
    rows = await account.confirmations()

    request = await account.propose(target)

    assert not request.seen_app_or_site
    assert request.related_examples == ()
    assert [example.confirmation_id for example in request.recent_examples] == [
        rows[third].id,
        rows[second].id,
    ]
    state = state_of(request)
    assert list(state) == [
        "labels",
        "recent_confirmed_examples",
        "preceding_activities",
        "activity",
    ]
    assert "similar_confirmed_examples" not in state
    assert state["preceding_activities"] == [
        {"app": "Editor", "title": "notes"},
        {"app": "Mail", "title": None},
        {"app": "Editor", "title": "todo"},
    ]
    proposal = await account.proposal()
    assert proposal.status == "ready"
    assert proposal.retrieved_example_ids == [str(rows[third].id), str(rows[second].id)]

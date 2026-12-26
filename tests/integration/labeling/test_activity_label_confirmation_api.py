import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx2
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from mosemo.entrypoints.api.contexts import LABELING, OBSERVATION_ACCEPTANCE
from mosemo.entrypoints.api.exception_handlers import register_exception_handlers
from mosemo.entrypoints.api.routes import v1_api_router
from mosemo.identity.bootstrap import IdentityConfig, create_account_directory
from mosemo.identity.domain.accounts import Account, AccountProvider
from mosemo.identity.domain.devices import Device
from mosemo.identity.infrastructure.tables import accounts
from mosemo.labeling.application import proposals as proposal_module
from mosemo.labeling.application.ports import LabelSuggester
from mosemo.labeling.application.proposals import (
    ConfirmedExampleSelector,
    NoProposalWorkError,
    ProposalClaim,
)
from mosemo.labeling.bootstrap import Labeling, LabelProposals
from mosemo.labeling.domain.confirmations import ActivityLabelConfirmation
from mosemo.labeling.domain.proposals import (
    ActivityLabelProposal,
    ActivityLabelProposalStatus,
)
from mosemo.labeling.domain.suggestions import (
    LabelCandidate,
    RepeatedSelection,
    SimilarSearch,
    SuggestionInput,
    SuggestionRateLimitedError,
    SuggestionResult,
)
from mosemo.labeling.infrastructure.tables import (
    activity_label_confirmations,
    activity_label_proposals,
)
from mosemo.labeling.presentation.schemas import SEGMENT_VERSION_PATTERN
from mosemo.labels.bootstrap import create_label_catalog
from mosemo.labels.domain.labels import Label, default_labels
from mosemo.labels.infrastructure.labels import LabelRepository
from mosemo.labels.infrastructure.tables import labels as label_table
from mosemo.observation.bootstrap import create_observation_timeline
from mosemo.platform.clock import utc_now
from mosemo.platform.database.engine import get_session
from mosemo.platform.database.persistence import account_lock_key
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.presentation.current_account import get_current_account
from tests.support.acceptance import FIXED_ACCEPTED_AT, pin_acceptance_clock
from tests.support.batches import batch_client, post_activity, receipt_for
from tests.support.clock import FakeClock
from tests.support.identity import (
    current_account_provider,
    delete_accounts,
    issue_access_token,
)
from tests.support.labeling import (
    FailingEmbedder,
    ProposalProcessor,
    ProposalScanner,
)

ARCHIVED_AT = datetime(2026, 9, 14, 2, tzinfo=UTC)


def detailed_context(name: str) -> dict[str, object]:
    return {
        "kind": "detailed",
        "app": {
            "bundleId": {"status": "captured", "value": "com.example.app"},
            "name": {"status": "captured", "value": name},
        },
        "window": {"status": "absent"},
        "web": {"kind": "not_applicable"},
    }


def observation_sequence(observed_at: str, token: int) -> int:
    # Label tests previously used sequence only as a unique token. Preserve all
    # timestamp/context/ID assertions with valid per-device observation chains.
    ticks = (
        datetime.fromisoformat(observed_at) - datetime(2026, 1, 1, tzinfo=UTC)
    ) // timedelta(microseconds=1)
    return ticks * 10000 + token


def activity_request(
    *,
    device_id: UUID,
    sequence: int,
    observed_at: str,
    context: Mapping[str, object],
) -> dict[str, object]:
    return {
        "deviceId": str(device_id),
        "eventId": str(uuid4()),
        "sequence": observation_sequence(observed_at, sequence),
        "recordType": "activity_observation",
        "observedAt": observed_at,
        "timezoneId": "Asia/Seoul",
        "utcOffsetMinutes": 540,
        "context": context,
    }


def state_change_request(
    *,
    device_id: UUID,
    sequence: int,
    observed_at: str,
) -> dict[str, object]:
    return {
        "deviceId": str(device_id),
        "eventId": str(uuid4()),
        "sequence": observation_sequence(observed_at, sequence),
        "recordType": "collection_state_changed",
        "observedAt": observed_at,
        "timezoneId": "Asia/Seoul",
        "utcOffsetMinutes": 540,
        "state": "suspended",
        "reason": "screen_locked",
    }


def auth_headers(identity_config: IdentityConfig, account_id: UUID) -> dict[str, str]:
    token = issue_access_token(identity_config, account_id, utc_now())
    return {"Authorization": f"Bearer {token}"}


async def upload_closed_detail(
    client: httpx2.AsyncClient,
    *,
    headers: dict[str, str],
    device_id: UUID,
    sequence: int,
    started_at: str,
    ended_at: str,
    name: str,
    context: Mapping[str, object] | None = None,
) -> tuple[UUID, str, str]:
    first = await post_activity(
        client,
        headers=headers,
        json=activity_request(
            device_id=device_id,
            sequence=sequence,
            observed_at=started_at,
            context=context or detailed_context(name),
        ),
    )
    assert first.status_code == 200
    closed = await post_activity(
        client,
        headers=headers,
        json=activity_request(
            device_id=device_id,
            sequence=sequence + 1,
            observed_at=ended_at,
            context={"kind": "opaque"},
        ),
    )
    assert closed.status_code == 200
    timeline = await client.get(
        f"/api/v1/activities/timeline?date={started_at[:10]}", headers=headers
    )
    segment_id = next(
        item["id"]
        for item in timeline.json()
        if item.get("context", {}).get("app", {}).get("name", {}).get("value") == name
    )
    state = await client.get(
        f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
    )
    assert state.status_code == 200
    return (
        UUID((await receipt_for(client, first)).results[0]["eventId"]),
        segment_id,
        state.json()["segmentVersion"],
    )


def segment_confirmation_item(
    segment: dict[str, Any], selection: dict[str, str]
) -> dict[str, Any]:
    return {
        "segmentId": segment["id"],
        "segmentVersion": segment["segmentVersion"],
        "selection": selection,
    }


def group_confirmation_items(
    group: dict[str, Any], selection: dict[str, str]
) -> list[dict[str, Any]]:
    segments = group["segments"]
    assert isinstance(segments, list)
    return [segment_confirmation_item(segment, selection) for segment in segments]


def group_confirmation_item(
    group: dict[str, Any], selection: dict[str, str]
) -> dict[str, Any]:
    items = group_confirmation_items(group, selection)
    assert len(items) == 1
    return items[0]


async def create_account_with_labels(
    session: AsyncSession,
) -> tuple[UUID, Device, UUID, UUID]:
    account = Account(
        provider=AccountProvider.KAKAO,
        provider_subject=f"label-confirmation-{uuid4()}",
    )
    session.add(account)
    await session.flush()
    device = Device(account_id=account.id, idempotency_key=uuid4())
    session.add(device)
    await session.flush()
    labels = default_labels(account.id)
    LabelRepository().add_all(session, labels)
    await session.flush()
    return account.id, device, labels[0].id, labels[1].id


@pytest_asyncio.fixture
async def label_api_client(
    integration_database_url: str,
    identity_config: IdentityConfig,
    acceptance_clock: FakeClock,
) -> AsyncIterator[
    tuple[httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI]
]:
    acceptance_clock.now = FIXED_ACCEPTED_AT
    engine = create_async_engine(integration_database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(v1_api_router)
    app.dependency_overrides[get_current_account] = current_account_provider(
        identity_config
    )

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    async with batch_client(app, session_factory) as client:
        yield client, session_factory, app
    await engine.dispose()


@pytest.mark.asyncio
async def test_known_segment_version_survives_proposal_and_confirmation(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    # Captured from the pre-relocation implementation for this fixed observation.
    expected_version = (
        "2f8b6cd2456ac93d7acb7c1279860b144f49dac1aefad62f374b9169f425409b"
    )
    try:
        observation = activity_request(
            device_id=device.id,
            sequence=1,
            observed_at="2026-09-14T00:00:00Z",
            context=detailed_context("편집기"),
        )
        observation["eventId"] = "00000000-0000-4000-8000-000000000047"
        uploaded = await post_activity(client, headers=headers, json=observation)
        assert uploaded.status_code == 200
        closed = await post_activity(
            client,
            headers=headers,
            json=state_change_request(
                device_id=device.id,
                sequence=2,
                observed_at="2026-09-14T00:00:30Z",
            ),
        )
        assert closed.status_code == 200
        timeline = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14", headers=headers
        )
        assert timeline.status_code == 200
        segment_id = next(
            item["id"]
            for item in timeline.json()
            if item.get("context", {}).get("kind") == "detailed"
        )
        state_url = f"/api/v1/activities/segments/{segment_id}/label-state"
        before = await client.get(state_url, headers=headers)
        assert before.status_code == 200
        assert before.json()["segmentVersion"] == expected_version

        clock = FakeClock(utc_now())
        processor = ProposalProcessor(
            session_factory,
            suggester=FixedSuggester(label_id),
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        scanner = ProposalScanner(
            session_factory,
            processor,
            clock=clock,
            timeline=create_observation_timeline(),
        )
        assert await scanner.run_once() == 1
        proposed = await client.get(state_url, headers=headers)
        assert proposed.status_code == 200
        assert proposed.json()["segmentVersion"] == expected_version
        assert proposed.json()["state"] == "pending"
        assert proposed.json()["proposal"]["status"] == "ready"

        confirmed = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": expected_version,
                "selection": {"kind": "label", "labelId": str(label_id)},
            },
        )
        assert confirmed.status_code == 200
        assert confirmed.json()["segmentVersion"] == expected_version
        assert confirmed.json()["state"] == "confirmed"
        assert confirmed.json()["proposal"]["status"] == "ready"
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_label_state_can_be_confirmed_and_corrected_over_http(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, learning_id = await create_account_with_labels(
            session
        )
        await session.commit()

    headers = auth_headers(identity_config, account_id)

    try:
        first = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=1,
                observed_at="2026-09-14T00:00:00Z",
                context=detailed_context("Editor"),
            ),
        )
        assert first.status_code == 200
        second = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=2,
                observed_at="2026-09-14T00:00:30Z",
                context={"kind": "opaque"},
            ),
        )
        assert second.status_code == 200

        timeline = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14",
            headers=headers,
        )
        assert timeline.status_code == 200
        segment = next(
            item
            for item in timeline.json()
            if item["context"].get("kind") == "detailed"
        )
        segment_id = segment["id"]

        pending = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state",
            headers=headers,
        )
        assert pending.status_code == 200
        pending_body = pending.json()
        assert pending_body["state"] == "pending"
        assert pending_body["proposal"] == {"status": "waiting"}
        assert len(pending_body["segmentVersion"]) == 64
        assert re.fullmatch(SEGMENT_VERSION_PATTERN, pending_body["segmentVersion"])

        confirmed = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": pending_body["segmentVersion"],
                "selection": {"kind": "label", "labelId": str(coding_id)},
            },
        )
        assert confirmed.status_code == 200
        assert confirmed.json()["selection"] == {
            "kind": "label",
            "labelId": str(coding_id),
        }

        corrected = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": pending_body["segmentVersion"],
                "selection": {"kind": "unclassified"},
            },
        )
        assert corrected.status_code == 200
        assert corrected.json()["selection"] == {"kind": "unclassified"}

        latest = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state",
            headers=headers,
        )
        assert latest.status_code == 200
        assert latest.json()["selection"] == {"kind": "unclassified"}

        corrected_label = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": pending_body["segmentVersion"],
                "selection": {"kind": "label", "labelId": str(learning_id)},
            },
        )
        assert corrected_label.status_code == 200
        assert corrected_label.json()["selection"] == {
            "kind": "label",
            "labelId": str(learning_id),
        }
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_confirming_a_label_group_applies_to_every_member(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        for sequence, observed_at, context in [
            (1, "2026-09-14T00:00:00Z", detailed_context("Editor")),
            (2, "2026-09-14T00:00:30Z", detailed_context("Browser")),
            (3, "2026-09-14T00:01:00Z", {"kind": "opaque"}),
        ]:
            response = await post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=sequence,
                    observed_at=observed_at,
                    context=context,
                ),
            )
            assert response.status_code == 200

        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        assert timeline.status_code == 200
        group = timeline.json()[0]
        assert group["itemType"] == "activity_group"
        assert len(group["segments"]) == 2

        confirmed = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=headers,
            json={
                "items": group_confirmation_items(
                    group, {"kind": "label", "labelId": str(coding_id)}
                )
            },
        )
        assert confirmed.status_code == 200
        results = confirmed.json()["items"]
        assert [result["segmentId"] for result in results] == [
            member["id"] for member in group["segments"]
        ]
        assert all(
            result["selection"] == {"kind": "label", "labelId": str(coding_id)}
            for result in results
        )

        updated = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        assert updated.status_code == 200
        assert updated.json()[0]["state"] == "confirmed"
        assert len(updated.json()[0]["segments"]) == 2
        assert updated.json()[1]["itemType"] == "opaque_activity"
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_batch_confirms_each_segment_in_a_group_with_its_own_selection(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        for sequence, observed_at, context in [
            (1, "2026-09-14T00:00:00Z", detailed_context("Editor")),
            (2, "2026-09-14T00:00:30Z", detailed_context("Browser")),
            (3, "2026-09-14T00:01:00Z", {"kind": "opaque"}),
        ]:
            response = await post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=sequence,
                    observed_at=observed_at,
                    context=context,
                ),
            )
            assert response.status_code == 200

        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        group = timeline.json()[0]
        assert group["itemType"] == "activity_group"
        assert len(group["segments"]) == 2

        first, second = group["segments"]
        confirmed = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=headers,
            json={
                "items": [
                    {
                        "segmentId": first["id"],
                        "segmentVersion": first["segmentVersion"],
                        "selection": {"kind": "label", "labelId": str(coding_id)},
                    },
                    {
                        "segmentId": second["id"],
                        "segmentVersion": second["segmentVersion"],
                        "selection": {"kind": "unclassified"},
                    },
                ]
            },
        )

        assert confirmed.status_code == 200
        results = confirmed.json()["items"]
        assert [result["segmentId"] for result in results] == [
            first["id"],
            second["id"],
        ]
        assert [result["selection"] for result in results] == [
            {"kind": "label", "labelId": str(coding_id)},
            {"kind": "unclassified"},
        ]
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_batch_confirms_different_choices_and_retries_without_changing_timestamps(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=3,
            started_at="2026-09-14T00:02:00Z",
            ended_at="2026-09-14T00:02:30Z",
            name="Browser",
        )
        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        groups = [
            item for item in timeline.json() if item["itemType"] == "activity_group"
        ]
        assert len(groups) == 2
        request = {
            "items": [
                group_confirmation_item(
                    groups[0], {"kind": "label", "labelId": str(coding_id)}
                ),
                group_confirmation_item(groups[1], {"kind": "unclassified"}),
            ]
        }

        confirmed = await client.post(
            "/api/v1/activities/label-confirmations", headers=headers, json=request
        )
        retried = await client.post(
            "/api/v1/activities/label-confirmations", headers=headers, json=request
        )

        assert confirmed.status_code == retried.status_code == 200
        assert retried.json() == confirmed.json()
        assert confirmed.json()["items"][0]["selection"] == {
            "kind": "label",
            "labelId": str(coding_id),
        }
        assert confirmed.json()["items"][1]["selection"] == {"kind": "unclassified"}
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_delayed_batch_retry_conflicts_after_a_put_correction(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, learning_id = await create_account_with_labels(
            session
        )
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        first_request = {
            "items": [
                group_confirmation_item(
                    timeline.json()[0],
                    {"kind": "label", "labelId": str(coding_id)},
                )
            ]
        }
        first = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=headers,
            json=first_request,
        )
        assert first.status_code == 200

        refreshed = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        segment = refreshed.json()[0]["segments"][0]
        correction = await client.put(
            f"/api/v1/activities/segments/{segment['id']}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": segment["segmentVersion"],
                "selection": {"kind": "label", "labelId": str(learning_id)},
            },
        )
        assert correction.status_code == 200
        assert refreshed.json()[0]["groupVersion"] != timeline.json()[0]["groupVersion"]

        delayed = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=headers,
            json=first_request,
        )
        latest = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )

        assert delayed.status_code == 409
        assert delayed.json()["error"]["status"] == "LABELING_CONFIRMATION_CONFLICT"
        assert latest.json()[0]["selection"]["labelId"] == str(learning_id)
        assert latest.json()[0]["groupVersion"] != refreshed.json()[0]["groupVersion"]
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_batch_conflict_does_not_apply_earlier_items(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, learning_id = await create_account_with_labels(
            session
        )
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=3,
            started_at="2026-09-14T00:02:00Z",
            ended_at="2026-09-14T00:02:30Z",
            name="Browser",
        )
        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        groups = [
            item for item in timeline.json() if item["itemType"] == "activity_group"
        ]
        first, second = groups
        second_segment = second["segments"][0]
        corrected = await client.put(
            f"/api/v1/activities/segments/{second_segment['id']}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": second_segment["segmentVersion"],
                "selection": {"kind": "label", "labelId": str(learning_id)},
            },
        )
        assert corrected.status_code == 200

        rejected = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=headers,
            json={
                "items": [
                    segment_confirmation_item(
                        first["segments"][0],
                        {"kind": "label", "labelId": str(coding_id)},
                    ),
                    segment_confirmation_item(second_segment, {"kind": "unclassified"}),
                ]
            },
        )
        current = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )

        assert rejected.status_code == 409
        assert rejected.json()["error"]["status"] == "LABELING_CONFIRMATION_CONFLICT"
        assert rejected.json()["error"]["details"][0]["loc"] == [
            "body",
            "items",
            1,
            "selection",
        ]
        states = {
            segment["id"]: (item["state"], item.get("selection"))
            for item in current.json()
            if item["itemType"] == "activity_group"
            for segment in item["segments"]
        }
        assert states[first["segments"][0]["id"]] == ("pending", None)
        assert states[second_segment["id"]] == (
            "confirmed",
            {
                "kind": "label",
                "labelId": str(learning_id),
                "displayName": "학습",
            },
        )
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_batch_with_stale_member_rolls_back_every_group_and_identifies_failure(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=3,
            started_at="2026-09-14T00:02:00Z",
            ended_at="2026-09-14T00:02:30Z",
            name="Browser",
        )
        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        groups = [
            item for item in timeline.json() if item["itemType"] == "activity_group"
        ]
        request = {
            "items": [
                group_confirmation_item(
                    group, {"kind": "label", "labelId": str(coding_id)}
                )
                for group in groups
            ]
        }
        late = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=5,
                observed_at="2026-09-14T00:02:15Z",
                context=detailed_context("Late change"),
            ),
        )
        assert late.status_code == 200

        rejected = await client.post(
            "/api/v1/activities/label-confirmations", headers=headers, json=request
        )
        current = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )

        assert rejected.status_code == 409
        assert rejected.json()["error"]["status"] == "LABELING_SEGMENT_CHANGED"
        assert rejected.json()["error"]["details"][0]["loc"] == [
            "body",
            "items",
            1,
            "segmentVersion",
        ]
        assert all(
            item["state"] == "pending"
            for item in current.json()
            if item["itemType"] == "activity_group"
        )
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_batch_accepts_one_segment_from_a_timeline_group(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        for sequence, observed_at, context in [
            (1, "2026-09-14T00:00:00Z", detailed_context("Editor")),
            (2, "2026-09-14T00:00:30Z", detailed_context("Browser")),
            (3, "2026-09-14T00:01:00Z", {"kind": "opaque"}),
        ]:
            response = await post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=sequence,
                    observed_at=observed_at,
                    context=context,
                ),
            )
            assert response.status_code == 200
        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        group = timeline.json()[0]
        assert len(group["segments"]) == 2
        item = segment_confirmation_item(
            group["segments"][0], {"kind": "label", "labelId": str(coding_id)}
        )

        confirmed = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=headers,
            json={"items": [item]},
        )
        current = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )

        assert confirmed.status_code == 200
        assert len(confirmed.json()["items"]) == 1
        assert confirmed.json()["items"][0]["segmentId"] == group["segments"][0]["id"]
        states = {
            segment["id"]: item["state"]
            for item in current.json()
            if item["itemType"] == "activity_group"
            for segment in item["segments"]
        }
        assert states == {
            group["segments"][0]["id"]: "confirmed",
            group["segments"][1]["id"]: "pending",
        }
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_batch_rejects_duplicate_member_targets_before_any_write(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        group = timeline.json()[0]

        rejected = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=headers,
            json={
                "items": [
                    group_confirmation_item(
                        group, {"kind": "label", "labelId": str(coding_id)}
                    ),
                    group_confirmation_item(group, {"kind": "unclassified"}),
                ]
            },
        )
        current = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )

        assert rejected.status_code == 422
        assert rejected.json()["error"]["status"] == "INVALID_ARGUMENT"
        assert rejected.json()["error"]["details"][0]["loc"] == [
            "body",
            "items",
            1,
            "segmentId",
        ]
        assert current.json()[0]["state"] == "pending"
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_batch_and_late_observation_never_attach_label_to_changed_activity(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        item = group_confirmation_item(
            timeline.json()[0], {"kind": "label", "labelId": str(coding_id)}
        )

        confirmed, late = await asyncio.gather(
            client.post(
                "/api/v1/activities/label-confirmations",
                headers=headers,
                json={"items": [item]},
            ),
            post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=3,
                    observed_at="2026-09-14T00:00:15Z",
                    context=detailed_context("Late change"),
                ),
            ),
        )
        current = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )

        assert late.status_code == 200
        assert confirmed.status_code in {200, 409}
        assert current.status_code == 200
        assert all(
            group["state"] == "pending"
            for group in current.json()
            if group["itemType"] == "activity_group"
        )
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_batch_rejects_foreign_segment_without_confirming_own_group(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        other_id, other_device, _, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    other_headers = auth_headers(identity_config, other_id)
    try:
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Owner",
        )
        await upload_closed_detail(
            client,
            headers=other_headers,
            device_id=other_device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Other",
        )
        owner_timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        other_timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=other_headers,
        )
        owner_group = owner_timeline.json()[0]
        own_item = group_confirmation_item(
            owner_group, {"kind": "label", "labelId": str(coding_id)}
        )
        foreign_item = group_confirmation_item(
            other_timeline.json()[0], {"kind": "unclassified"}
        )

        foreign = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=headers,
            json={"items": [own_item, foreign_item]},
        )
        assert foreign.status_code == 404
        assert foreign.json()["error"]["status"] == "LABELING_SEGMENT_NOT_FOUND"
        assert foreign.json()["error"]["details"][0]["loc"] == [
            "body",
            "items",
            1,
            "segmentId",
        ]

        current = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        assert current.json()[0]["state"] == "pending"
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id, other_id))
            await session.commit()


@pytest.mark.asyncio
async def test_batch_rejects_archived_label(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        item = group_confirmation_item(
            timeline.json()[0], {"kind": "label", "labelId": str(coding_id)}
        )
        async with session_factory() as session:
            archived = await session.get(Label, coding_id)
            assert archived is not None
            archived.archived_at = ARCHIVED_AT
            await session.commit()

        unavailable = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=headers,
            json={"items": [item]},
        )

        assert unavailable.status_code == 404
        assert unavailable.json()["error"]["status"] == "LABEL_NOT_AVAILABLE"
        assert unavailable.json()["error"]["details"][0]["loc"] == [
            "body",
            "items",
            0,
            "selection",
        ]
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_batch_rejects_opaque_segment(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, _, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        _, opaque = timeline.json()
        not_labelable = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=headers,
            json={
                "items": [
                    {
                        "segmentId": opaque["id"],
                        "segmentVersion": "0" * 64,
                        "selection": {"kind": "unclassified"},
                    }
                ]
            },
        )

        assert not_labelable.status_code == 409
        assert not_labelable.json()["error"]["status"] == (
            "LABELING_SEGMENT_NOT_LABELABLE"
        )
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_batch_requires_authentication(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
) -> None:
    client, _, _ = label_api_client
    unauthenticated = await client.post(
        "/api/v1/activities/label-confirmations",
        json={"items": []},
    )
    assert unauthenticated.status_code == 401


@pytest.mark.asyncio
async def test_batch_rejects_empty_items(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, _, _ = label_api_client
    response = await client.post(
        "/api/v1/activities/label-confirmations",
        headers=auth_headers(identity_config, uuid4()),
        json={"items": []},
    )

    assert response.status_code == 422
    assert response.json()["error"]["status"] == "INVALID_ARGUMENT"
    assert response.json()["error"]["details"][0]["loc"] == ["body", "items"]


@pytest.mark.asyncio
async def test_batch_lock_contention_returns_retry_after(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, _, _, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        async with session_factory() as holder, holder.begin():
            await holder.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": account_lock_key(account_id)},
            )
            duplicate_item = {
                "segmentId": str(uuid4()),
                "segmentVersion": "0" * 64,
                "selection": {"kind": "unclassified"},
            }
            duplicate = await client.post(
                "/api/v1/activities/label-confirmations",
                headers=headers,
                json={"items": [duplicate_item, duplicate_item]},
            )
            assert duplicate.status_code == 422
            assert duplicate.json()["error"]["details"][0]["loc"] == [
                "body",
                "items",
                1,
                "segmentId",
            ]
            response = await client.post(
                "/api/v1/activities/label-confirmations",
                headers=headers,
                json={
                    "items": [
                        {
                            "segmentId": str(uuid4()),
                            "segmentVersion": "0" * 64,
                            "selection": {"kind": "unclassified"},
                        }
                    ]
                },
            )

        assert response.status_code == 503
        assert response.json()["error"]["status"] == "ACTIVITY_TIMELINE_BUSY"
        assert response.headers["Retry-After"] == "1"
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_batch_uses_user_choices_with_ready_and_waiting_proposals(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, learning_id = await create_account_with_labels(
            session
        )
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        first_event_id, _, _ = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=3,
            started_at="2026-09-14T00:02:00Z",
            ended_at="2026-09-14T00:02:30Z",
            name="Browser",
        )
        processor = ProposalProcessor(
            session_factory,
            suggester=FixedSuggester(coding_id),
            clock=FakeClock(utc_now()),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await processor.process_candidate(account_id, first_event_id)
        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        groups = [
            item for item in timeline.json() if item["itemType"] == "activity_group"
        ]

        confirmed = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=headers,
            json={
                "items": [
                    group_confirmation_item(
                        groups[0],
                        {"kind": "label", "labelId": str(learning_id)},
                    ),
                    group_confirmation_item(groups[1], {"kind": "unclassified"}),
                ]
            },
        )

        assert confirmed.status_code == 200
        first = confirmed.json()["items"][0]
        second = confirmed.json()["items"][1]
        assert first["selection"]["labelId"] == str(learning_id)
        assert first["proposal"]["selection"]["labelId"] == str(coding_id)
        assert second["selection"] == {"kind": "unclassified"}
        assert second["proposal"] is None
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


class FixedSuggester:
    def __init__(self, label_id: UUID) -> None:
        self.label_id = label_id
        self.inputs: list[SuggestionInput] = []

    async def suggest(self, request: SuggestionInput) -> SuggestionResult:
        self.inputs.append(request)
        return SuggestionResult(
            label_id=self.label_id,
            provider="test",
            model="fixed",
            prompt_version="v1",
            input_tokens=10,
            output_tokens=2,
            confidence=0.83,
        )


class RecoveringSuggester:
    def __init__(self) -> None:
        self.calls = 0

    async def suggest(self, request: SuggestionInput) -> SuggestionResult:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("temporary provider failure")
        return SuggestionResult(
            label_id=None,
            provider="test",
            model="fixed",
            prompt_version="v1",
            input_tokens=None,
            output_tokens=None,
            confidence=0.6,
        )


class FailingSuggester:
    def __init__(self) -> None:
        self.calls = 0

    async def suggest(self, request: SuggestionInput) -> SuggestionResult:
        self.calls += 1
        raise RuntimeError("provider unavailable")


class RateLimitedSuggester(FixedSuggester):
    """Answers HTTP 429 while `limited`, then the fixed label."""

    def __init__(self, label_id: UUID) -> None:
        super().__init__(label_id)
        self.limited = True
        self.calls = 0

    async def suggest(self, request: SuggestionInput) -> SuggestionResult:
        self.calls += 1
        if self.limited:
            raise SuggestionRateLimitedError("Jev answered HTTP 429")
        return await super().suggest(request)


class ScriptedSuggester:
    """Raises the scripted errors in order, one per call."""

    def __init__(self, *errors: Exception) -> None:
        self.errors = list(errors)
        self.calls = 0

    async def suggest(self, request: SuggestionInput) -> SuggestionResult:
        self.calls += 1
        raise self.errors.pop(0)


async def find_proposal(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    account_id: UUID,
    first_event_id: UUID,
) -> ActivityLabelProposal | None:
    async with session_factory() as session:
        return await session.scalar(
            select(ActivityLabelProposal).where(
                activity_label_proposals.c.account_id == account_id,
                activity_label_proposals.c.first_event_id == first_event_id,
            )
        )


class CallbackSuggester(FixedSuggester):
    def __init__(self, label_id: UUID, callback: Callable[[], Awaitable[None]]) -> None:
        super().__init__(label_id)
        self.callback = callback

    async def suggest(self, request: SuggestionInput) -> SuggestionResult:
        result = await super().suggest(request)
        await self.callback()
        return result


class BlockingSuggester(FixedSuggester):
    def __init__(self, label_id: UUID) -> None:
        super().__init__(label_id)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def suggest(self, request: SuggestionInput) -> SuggestionResult:
        self.started.set()
        await self.release.wait()
        return await super().suggest(request)


class CountingProposalProcessor(ProposalProcessor):
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        suggester: LabelSuggester,
        clock: Clock,
    ) -> None:
        super().__init__(
            session_factory,
            suggester=suggester,
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        self.candidates: list[tuple[UUID, UUID]] = []

    async def process_candidate(self, account_id: UUID, first_event_id: UUID) -> bool:
        self.candidates.append((account_id, first_event_id))
        return await super().process_candidate(account_id, first_event_id)


@pytest.mark.asyncio
async def test_worker_proposal_is_visible_but_not_confirmed_over_http(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, learning_id = await create_account_with_labels(
            session
        )
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        browser_context = detailed_context("Editor")
        browser_context["web"] = {
            "kind": "browser",
            "tabTitle": {"status": "captured", "value": "Keyboard comparison"},
            "url": {
                "status": "captured",
                "value": "https://example.com/private?token=secret#fragment",
            },
        }
        event_id, segment_id, version = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
            context=browser_context,
        )

        suggester = FixedSuggester(coding_id)
        processor = ProposalProcessor(
            session_factory,
            suggester=suggester,
            clock=FakeClock(utc_now()),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        await processor.process_candidate(account_id, event_id)
        assert "web_host: example.com" in suggester.inputs[0].activity
        assert "private" not in suggester.inputs[0].activity
        assert "secret" not in suggester.inputs[0].activity

        state = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert state.status_code == 200
        assert state.json()["state"] == "pending"
        assert state.json()["proposal"]["status"] == "ready"
        assert state.json()["proposal"]["selection"] == {
            "kind": "label",
            "labelId": str(coding_id),
        }

        corrected = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": version,
                "selection": {"kind": "label", "labelId": str(learning_id)},
            },
        )
        assert corrected.status_code == 200
        assert corrected.json()["selection"]["labelId"] == str(learning_id)
        assert corrected.json()["proposal"]["selection"]["labelId"] == str(coding_id)
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_user_can_confirm_unclassified_after_proposal_failure(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, _, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, segment_id, version = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        processor = ProposalProcessor(
            session_factory,
            suggester=RecoveringSuggester(),
            clock=FakeClock(datetime(2026, 9, 14, 1, tzinfo=UTC)),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await processor.process_candidate(account_id, event_id)

        confirmed = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": version,
                "selection": {"kind": "unclassified"},
            },
        )
        assert confirmed.status_code == 200
        assert confirmed.json()["state"] == "confirmed"
        assert confirmed.json()["selection"] == {"kind": "unclassified"}
        assert confirmed.json()["proposal"] is None
        state = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert state.json() == confirmed.json()
    finally:
        async with session_factory() as session, session.begin():
            await session.execute(delete_accounts(account_id))


@pytest.mark.asyncio
async def test_failed_proposal_stays_pending_then_retries_as_unclassified(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, _, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, segment_id, _ = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        clock = FakeClock(datetime(2026, 9, 14, 1, tzinfo=UTC))
        suggester = RecoveringSuggester()
        processor = ProposalProcessor(
            session_factory,
            suggester=suggester,
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await processor.process_candidate(account_id, event_id)
        failed = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert failed.json()["state"] == "pending"
        assert failed.json()["proposal"] == {"status": "failed"}
        assert not await processor.process_candidate(account_id, event_id)
        assert suggester.calls == 1

        clock.advance(timedelta(minutes=1, seconds=1))
        assert await processor.process_candidate(account_id, event_id)
        ready = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert ready.json()["state"] == "pending"
        assert ready.json()["proposal"]["selection"] == {"kind": "unclassified"}
        assert not await processor.process_candidate(account_id, event_id)
        assert suggester.calls == 2
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_three_failed_attempts_leave_the_proposal_pending_for_review(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, _, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, segment_id, _ = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        clock = FakeClock(datetime(2026, 9, 14, 1, tzinfo=UTC))
        suggester = FailingSuggester()
        processor = ProposalProcessor(
            session_factory,
            suggester=suggester,
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        for delay in (0, 1, 5):
            clock.advance(timedelta(minutes=delay, seconds=1))
            assert await processor.process_candidate(account_id, event_id)
        clock.advance(timedelta(days=1))
        assert not await processor.process_candidate(account_id, event_id)
        assert suggester.calls == 3
        async with session_factory() as session:
            proposal = await session.scalar(
                select(ActivityLabelProposal).where(
                    activity_label_proposals.c.account_id == account_id,
                    activity_label_proposals.c.first_event_id == event_id,
                )
            )
            assert proposal is not None
            assert proposal.status is ActivityLabelProposalStatus.FAILED
            assert (
                await session.scalar(
                    text(
                        "SELECT status FROM activity_label_proposals "
                        "WHERE id = :proposal_id"
                    ),
                    {"proposal_id": proposal.id},
                )
                == "failed"
            )
            assert proposal.attempt_count == 3
        state = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert state.json()["state"] == "pending"
        assert state.json()["proposal"] == {"status": "failed"}
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_rate_limit_gives_back_the_attempt_and_shows_waiting(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    """#535 AC-3: a 429 is not counted and the next run proposes at once."""
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, segment_id, _ = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        suggester = RateLimitedSuggester(label_id)
        processor = ProposalProcessor(
            session_factory,
            suggester=suggester,
            clock=FakeClock(datetime(2026, 9, 14, 1, tzinfo=UTC)),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        with pytest.raises(SuggestionRateLimitedError):
            await processor.process_candidate(account_id, event_id)

        proposal = await find_proposal(
            session_factory, account_id=account_id, first_event_id=event_id
        )
        assert proposal is not None
        assert proposal.status is ActivityLabelProposalStatus.PROCESSING
        assert proposal.attempt_count == 0
        assert proposal.next_attempt_at is None
        assert proposal.lease_token is None
        assert proposal.lease_expires_at is None
        state = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert state.json()["state"] == "pending"
        assert state.json()["proposal"] == {"status": "waiting"}

        suggester.limited = False
        assert await processor.process_candidate(account_id, event_id)
        proposal = await find_proposal(
            session_factory, account_id=account_id, first_event_id=event_id
        )
        assert proposal is not None
        assert proposal.status is ActivityLabelProposalStatus.READY
        assert proposal.attempt_count == 1
        assert suggester.calls == 2
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_rate_limit_keeps_earlier_failures_and_the_three_attempt_limit(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    """#535 AC-4: two failures, a 429, then a third failure ends the proposal."""
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, _, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, _, _ = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        clock = FakeClock(datetime(2026, 9, 14, 1, tzinfo=UTC))
        suggester = ScriptedSuggester(
            RuntimeError("provider unavailable"),
            RuntimeError("provider unavailable"),
            SuggestionRateLimitedError("Jev answered HTTP 429"),
            RuntimeError("provider unavailable"),
        )
        processor = ProposalProcessor(
            session_factory,
            suggester=suggester,
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        for delay in (0, 1):
            clock.advance(timedelta(minutes=delay, seconds=1))
            assert await processor.process_candidate(account_id, event_id)
        clock.advance(timedelta(minutes=5, seconds=1))
        with pytest.raises(SuggestionRateLimitedError):
            await processor.process_candidate(account_id, event_id)
        proposal = await find_proposal(
            session_factory, account_id=account_id, first_event_id=event_id
        )
        assert proposal is not None
        assert proposal.attempt_count == 2

        assert await processor.process_candidate(account_id, event_id)
        clock.advance(timedelta(days=1))
        assert not await processor.process_candidate(account_id, event_id)
        assert suggester.calls == 4
        proposal = await find_proposal(
            session_factory, account_id=account_id, first_event_id=event_id
        )
        assert proposal is not None
        assert proposal.status is ActivityLabelProposalStatus.FAILED
        assert proposal.attempt_count == 3
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_rate_limit_after_an_expired_lease_keeps_the_newer_claim(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    """#535: a late 429 gives back nothing once another worker claimed again."""
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, _, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, _, _ = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        clock = FakeClock(datetime(2026, 9, 14, 1, tzinfo=UTC))
        newer_claims: list[ProposalClaim] = []

        class ReclaimedSuggester:
            async def suggest(self, request: SuggestionInput) -> SuggestionResult:
                clock.advance(timedelta(minutes=2, seconds=1))
                newer_claims.append(await processor._claim(account_id, event_id))
                raise SuggestionRateLimitedError("Jev answered HTTP 429")

        processor = ProposalProcessor(
            session_factory,
            suggester=ReclaimedSuggester(),
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        with pytest.raises(SuggestionRateLimitedError):
            await processor.process_candidate(account_id, event_id)

        proposal = await find_proposal(
            session_factory, account_id=account_id, first_event_id=event_id
        )
        assert proposal is not None
        assert proposal.status is ActivityLabelProposalStatus.PROCESSING
        assert proposal.attempt_count == 2
        assert proposal.lease_token == newer_claims[0].lease_token
        assert proposal.lease_expires_at is not None
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_rate_limit_stops_the_sweep_until_the_next_run(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#535 AC-5: the first 429 ends the run; the next run finishes both."""
    # Alembic's logging setup, run by the database fixture, disables loggers
    # that already exist.
    monkeypatch.setattr(proposal_module.logger, "disabled", False)
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    clock = FakeClock(utc_now())
    try:
        event_ids = [
            (
                await upload_closed_detail(
                    client,
                    headers=headers,
                    device_id=device.id,
                    sequence=index * 2 + 1,
                    started_at=f"2026-09-14T00:{index:02d}:00Z",
                    ended_at=f"2026-09-14T00:{index:02d}:30Z",
                    name=f"Editor {index}",
                )
            )[0]
            for index in range(2)
        ]
        suggester = RateLimitedSuggester(label_id)
        scanner = ProposalScanner(
            session_factory,
            CountingProposalProcessor(
                session_factory, suggester=suggester, clock=clock
            ),
            clock=clock,
            timeline=create_observation_timeline(),
        )

        with caplog.at_level(logging.WARNING, logger="mosemo.labeling"):
            assert await scanner.run_sweep() == 0

        assert suggester.calls == 1
        assert (
            await find_proposal(
                session_factory, account_id=account_id, first_event_id=event_ids[1]
            )
            is None
        )
        warnings = [
            record
            for record in caplog.records
            if record.levelno == logging.WARNING
            and getattr(record, "operation", None) == "label_proposal_sweep"
        ]
        assert len(warnings) == 1
        assert "HTTP 429" in warnings[0].getMessage()

        suggester.limited = False
        assert await scanner.run_sweep() == 2
        for event_id in event_ids:
            proposal = await find_proposal(
                session_factory, account_id=account_id, first_event_id=event_id
            )
            assert proposal is not None
            assert proposal.status is ActivityLabelProposalStatus.READY
            assert proposal.attempt_count == 1
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_claim_without_work_raises_and_commits_expired_final_lease(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, _, _ = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        clock = FakeClock(datetime(2026, 9, 14, 1, tzinfo=UTC))
        processor = ProposalProcessor(
            session_factory,
            suggester=FixedSuggester(label_id),
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        with pytest.raises(NoProposalWorkError):
            await processor._claim(account_id, uuid4())

        assert await processor.process_candidate(account_id, event_id)
        with pytest.raises(NoProposalWorkError):
            await processor._claim(account_id, event_id)

        async with session_factory() as session, session.begin():
            proposal = await session.scalar(
                select(ActivityLabelProposal).where(
                    activity_label_proposals.c.account_id == account_id,
                    activity_label_proposals.c.first_event_id == event_id,
                )
            )
            assert proposal is not None
            proposal.status = ActivityLabelProposalStatus.PROCESSING
            proposal.attempt_count = 3
            proposal.lease_token = uuid4()
            proposal.lease_expires_at = clock.now - timedelta(seconds=1)

        with pytest.raises(NoProposalWorkError):
            await processor._claim(account_id, event_id)

        async with session_factory() as session:
            proposal = await session.scalar(
                select(ActivityLabelProposal).where(
                    activity_label_proposals.c.account_id == account_id,
                    activity_label_proposals.c.first_event_id == event_id,
                )
            )
            assert proposal is not None
            assert proposal.status is ActivityLabelProposalStatus.FAILED
            assert proposal.lease_token is None
            assert proposal.lease_expires_at is None
            assert proposal.attempt_count == 3
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_scanner_discovers_explicit_and_silence_closed_details_only(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
    acceptance_clock: FakeClock,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        open_account_id, open_device, _, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    open_headers = auth_headers(identity_config, open_account_id)
    clock = FakeClock(utc_now())
    try:
        for sequence, observed_at, context in (
            (1, "2026-09-14T00:00:00Z", detailed_context("Explicit")),
            (2, "2026-09-14T00:00:30Z", {"kind": "opaque"}),
        ):
            response = await post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=sequence,
                    observed_at=observed_at,
                    context=context,
                ),
            )
            assert response.status_code == 200
        gap = await post_activity(
            client,
            headers=headers,
            json=state_change_request(
                device_id=device.id,
                sequence=3,
                observed_at="2026-09-14T00:01:00Z",
            ),
        )
        assert gap.status_code == 200
        silence_record = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=4,
                observed_at="2026-09-14T00:02:00Z",
                context=detailed_context("Silence"),
            ),
        )
        assert silence_record.status_code == 200
        # The open record is observed now, so accept it now.
        acceptance_clock.now = clock.now
        open_record = await post_activity(
            client,
            headers=open_headers,
            json=activity_request(
                device_id=open_device.id,
                sequence=1,
                observed_at=clock.now.isoformat().replace("+00:00", "Z"),
                context=detailed_context("Open"),
            ),
        )
        assert open_record.status_code == 200

        suggester = FixedSuggester(label_id)
        processor = ProposalProcessor(
            session_factory,
            suggester=suggester,
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        scanner = ProposalScanner(
            session_factory,
            processor,
            clock=clock,
            timeline=create_observation_timeline(),
        )
        assert await scanner.run_once() == 2
        assert len(suggester.inputs) == 2
        assert await scanner.run_once() == 0

        timeline = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14", headers=headers
        )
        for segment in timeline.json():
            if segment.get("context", {}).get("kind") == "detailed":
                state = await client.get(
                    f"/api/v1/activities/segments/{segment['id']}/label-state",
                    headers=headers,
                )
                assert state.json()["proposal"]["status"] == "ready"
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id, open_account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_scanner_bounds_batches_and_skips_currently_completed_versions(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    clock = FakeClock(utc_now())
    records: list[tuple[UUID, str, str]] = []
    try:
        for index in range(6):
            minute = index
            event_id, segment_id, version = await upload_closed_detail(
                client,
                headers=headers,
                device_id=device.id,
                sequence=index * 2 + 1,
                started_at=f"2026-09-14T00:{minute:02d}:00Z",
                ended_at=f"2026-09-14T00:{minute:02d}:30Z",
                name=f"Editor {index}",
            )
            records.append((event_id, segment_id, version))

        completed_suggester = FixedSuggester(label_id)
        completed_processor = ProposalProcessor(
            session_factory,
            suggester=completed_suggester,
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        for event_id, _, _ in records[:4]:
            assert await completed_processor.process_candidate(account_id, event_id)

        _, segment_id, version = records[4]
        confirmation = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": version,
                "selection": {"kind": "label", "labelId": str(label_id)},
            },
        )
        assert confirmation.status_code == 200
        late_observation = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=13,
                observed_at="2026-09-14T00:00:15Z",
                context=detailed_context("Rebuilt Editor"),
            ),
        )
        assert late_observation.status_code == 200

        scanner_suggester = FixedSuggester(label_id)
        processor = CountingProposalProcessor(
            session_factory, suggester=scanner_suggester, clock=clock
        )
        scanner = ProposalScanner(
            session_factory,
            processor,
            clock=clock,
            timeline=create_observation_timeline(),
        )
        total_scanned = 0
        processed = 0
        while True:
            batch = await scanner.run_batch(max_scanned=2)
            assert batch.scanned <= 2
            total_scanned += batch.scanned
            processed += batch.processed
            if batch.sweep_complete:
                break

        assert total_scanned >= 6
        assert processed >= 2
        assert len(processor.candidates) == processed
        activities = {request.activity for request in scanner_suggester.inputs}
        assert any(activity.endswith("Editor 5") for activity in activities)
        async with session_factory() as session:
            rebuilt_proposals = list(
                (
                    await session.scalars(
                        select(ActivityLabelProposal).where(
                            activity_label_proposals.c.account_id == account_id,
                            activity_label_proposals.c.first_event_id == records[0][0],
                        )
                    )
                ).all()
            )
        assert len(rebuilt_proposals) == 2
        assert all(
            proposal.status is ActivityLabelProposalStatus.READY
            for proposal in rebuilt_proposals
        )

        prior_calls = len(scanner_suggester.inputs)
        next_batch = await scanner.run_batch(max_scanned=2)
        assert next_batch.processed == 0
        assert len(scanner_suggester.inputs) == prior_calls
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_scanner_sweep_processes_every_page_until_complete(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    clock = FakeClock(utc_now())
    event_ids: list[UUID] = []
    try:
        for index in range(5):
            event_id, _, _ = await upload_closed_detail(
                client,
                headers=headers,
                device_id=device.id,
                sequence=index * 2 + 1,
                started_at=f"2026-09-14T00:{index:02d}:00Z",
                ended_at=f"2026-09-14T00:{index:02d}:30Z",
                name=f"Editor {index}",
            )
            event_ids.append(event_id)
        completed_processor = ProposalProcessor(
            session_factory,
            suggester=FixedSuggester(label_id),
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await completed_processor.process_candidate(account_id, event_ids[0])

        suggester = FixedSuggester(label_id)
        processor = CountingProposalProcessor(
            session_factory, suggester=suggester, clock=clock
        )
        scanner = ProposalScanner(
            session_factory,
            processor,
            clock=clock,
            timeline=create_observation_timeline(),
        )

        processed = await scanner.run_sweep(max_scanned=2)

        assert processed == len(processor.candidates)
        assert {
            first_event_id
            for candidate_account_id, first_event_id in processor.candidates
            if candidate_account_id == account_id
        } == set(event_ids[1:])
        async with session_factory() as session:
            proposals = list(
                (
                    await session.scalars(
                        select(ActivityLabelProposal).where(
                            activity_label_proposals.c.account_id == account_id
                        )
                    )
                ).all()
            )
        assert {proposal.first_event_id for proposal in proposals} == set(event_ids)
        assert all(
            proposal.status is ActivityLabelProposalStatus.READY
            for proposal in proposals
        )

        prior_calls = len(suggester.inputs)
        assert await scanner.run_sweep(max_scanned=2) == 0
        assert len(suggester.inputs) == prior_calls
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_next_proposal_uses_only_owners_latest_confirmation_and_stays_stable(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, learning_id = await create_account_with_labels(
            session
        )
        other_id, other_device, other_label_id, _ = await create_account_with_labels(
            session
        )
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    other_headers = auth_headers(identity_config, other_id)
    try:
        _, first_segment_id, first_version = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="First",
        )
        first_confirm = await client.put(
            f"/api/v1/activities/segments/{first_segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": first_version,
                "selection": {"kind": "label", "labelId": str(coding_id)},
            },
        )
        assert first_confirm.status_code == 200
        corrected = await client.put(
            f"/api/v1/activities/segments/{first_segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": first_version,
                "selection": {"kind": "label", "labelId": str(learning_id)},
            },
        )
        assert corrected.status_code == 200

        _, other_segment_id, other_version = await upload_closed_detail(
            client,
            headers=other_headers,
            device_id=other_device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Other",
        )
        other_confirm = await client.put(
            f"/api/v1/activities/segments/{other_segment_id}/label-confirmation",
            headers=other_headers,
            json={
                "segmentVersion": other_version,
                "selection": {"kind": "label", "labelId": str(other_label_id)},
            },
        )
        assert other_confirm.status_code == 200

        event_id, second_segment_id, _ = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=3,
            started_at="2026-09-14T00:02:00Z",
            ended_at="2026-09-14T00:02:30Z",
            name="Second",
        )
        suggester = FixedSuggester(coding_id)
        processor = ProposalProcessor(
            session_factory,
            suggester=suggester,
            clock=FakeClock(utc_now()),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await processor.process_candidate(account_id, event_id)
        assert len(suggester.inputs) == 1
        assert [example.label_id for example in suggester.inputs[0].examples] == [
            learning_id
        ]

        changed_history = await client.put(
            f"/api/v1/activities/segments/{first_segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": first_version,
                "selection": {"kind": "label", "labelId": str(coding_id)},
            },
        )
        assert changed_history.status_code == 200
        assert not await processor.process_candidate(account_id, event_id)
        assert len(suggester.inputs) == 1
        state = await client.get(
            f"/api/v1/activities/segments/{second_segment_id}/label-state",
            headers=headers,
        )
        assert state.json()["proposal"]["selection"]["labelId"] == str(coding_id)
        assert state.json()["state"] == "pending"
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id, other_id))
            await session.commit()


@pytest.mark.asyncio
async def test_proposal_examples_skip_stale_and_archived_confirmations(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        (
            account_id,
            device,
            archived_label_id,
            active_label_id,
        ) = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        target = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Target",
        )
        examples = {
            "active": await upload_closed_detail(
                client,
                headers=headers,
                device_id=device.id,
                sequence=3,
                started_at="2026-09-14T00:02:00Z",
                ended_at="2026-09-14T00:02:30Z",
                name="Active example",
            ),
            "unclassified": await upload_closed_detail(
                client,
                headers=headers,
                device_id=device.id,
                sequence=5,
                started_at="2026-09-14T00:04:00Z",
                ended_at="2026-09-14T00:04:30Z",
                name="Unclassified example",
            ),
            "archived": await upload_closed_detail(
                client,
                headers=headers,
                device_id=device.id,
                sequence=7,
                started_at="2026-09-14T00:06:00Z",
                ended_at="2026-09-14T00:06:30Z",
                name="Archived example",
            ),
            "stale": await upload_closed_detail(
                client,
                headers=headers,
                device_id=device.id,
                sequence=9,
                started_at="2026-09-14T00:08:00Z",
                ended_at="2026-09-14T00:08:30Z",
                name="Stale example",
            ),
        }
        selections = {
            "active": {"kind": "label", "labelId": str(active_label_id)},
            "unclassified": {"kind": "unclassified"},
            "archived": {"kind": "label", "labelId": str(archived_label_id)},
            "stale": {"kind": "label", "labelId": str(active_label_id)},
        }
        for name, (_, segment_id, version) in examples.items():
            response = await client.put(
                f"/api/v1/activities/segments/{segment_id}/label-confirmation",
                headers=headers,
                json={"segmentVersion": version, "selection": selections[name]},
            )
            assert response.status_code == 200

        async with session_factory() as session, session.begin():
            confirmations = (
                await session.scalars(
                    select(ActivityLabelConfirmation).where(
                        activity_label_confirmations.c.account_id == account_id
                    )
                )
            ).all()
            by_event_id = {row.first_event_id: row for row in confirmations}
            offsets = {
                "active": 1,
                "unclassified": 2,
                "archived": 4,
                "stale": 3,
            }
            base_time = datetime(2026, 9, 14, tzinfo=UTC)
            for name, (event_id, _, _) in examples.items():
                by_event_id[event_id].updated_at = base_time + timedelta(
                    minutes=offsets[name]
                )
            by_event_id[examples["stale"][0]].segment_version = "0" * 64
            label = await session.get(Label, archived_label_id)
            assert label is not None
            label.archived_at = ARCHIVED_AT

        suggester = FixedSuggester(active_label_id)
        processor = ProposalProcessor(
            session_factory,
            suggester=suggester,
            clock=FakeClock(utc_now()),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await processor.process_candidate(account_id, target[0])

        actual = suggester.inputs[0].examples
        assert [example.confirmation_id for example in actual] == [
            by_event_id[examples["unclassified"][0]].id,
            by_event_id[examples["active"][0]].id,
        ]
        assert [example.label_id for example in actual] == [None, active_label_id]
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_proposal_examples_skip_confirmations_whose_segment_is_gone(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, _, label_id = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        target = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Target",
        )
        examples = [
            await upload_closed_detail(
                client,
                headers=headers,
                device_id=device.id,
                sequence=3 + index * 2,
                started_at=f"2026-09-14T00:0{2 + index * 2}:00Z",
                ended_at=f"2026-09-14T00:0{2 + index * 2}:30Z",
                name=f"Example {index}",
            )
            for index in range(3)
        ]
        for _, segment_id, version in examples:
            response = await client.put(
                f"/api/v1/activities/segments/{segment_id}/label-confirmation",
                headers=headers,
                json={
                    "segmentVersion": version,
                    "selection": {"kind": "label", "labelId": str(label_id)},
                },
            )
            assert response.status_code == 200

        async with session_factory() as session, session.begin():
            confirmations = (
                await session.scalars(
                    select(ActivityLabelConfirmation).where(
                        activity_label_confirmations.c.account_id == account_id
                    )
                )
            ).all()
            by_event_id = {row.first_event_id: row for row in confirmations}
            base_time = datetime(2026, 9, 14, tzinfo=UTC)
            for index, (event_id, _, _) in enumerate(examples):
                by_event_id[event_id].updated_at = base_time + timedelta(minutes=index)
            # The newest-but-one confirmation outlives its segment, as after a
            # timeline rebuild, and shares the first page with a usable example.
            await session.execute(
                text("DELETE FROM activity_timeline_segments WHERE id = :id"),
                {"id": examples[1][1]},
            )

        suggester = FixedSuggester(label_id)
        processor = ProposalProcessor(
            session_factory,
            suggester=suggester,
            clock=FakeClock(utc_now()),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await processor.process_candidate(account_id, target[0])

        assert [
            example.confirmation_id for example in suggester.inputs[0].examples
        ] == [
            by_event_id[examples[2][0]].id,
            by_event_id[examples[0][0]].id,
        ]
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_archived_suggestion_is_retained_and_blocks_label_deletion(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, segment_id, version = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        processor = ProposalProcessor(
            session_factory,
            suggester=FixedSuggester(label_id),
            clock=FakeClock(utc_now()),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await processor.process_candidate(account_id, event_id)
        async with session_factory() as session, session.begin():
            label = await session.get(Label, label_id)
            assert label is not None
            label.archived_at = ARCHIVED_AT
        async with session_factory() as session:
            with pytest.raises(IntegrityError):
                async with session.begin():
                    await session.execute(
                        delete(Label).where(label_table.c.id == label_id)
                    )

        state = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert state.json()["proposal"]["selection"] == {
            "kind": "label",
            "labelId": str(label_id),
        }
        unavailable = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": version,
                "selection": {"kind": "label", "labelId": str(label_id)},
            },
        )
        assert unavailable.status_code == 404
        assert unavailable.json()["error"]["status"] == "LABEL_NOT_AVAILABLE"
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_confirmation_during_model_call_does_not_publish_a_proposal(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, segment_id, version = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )

        async def confirm_while_running() -> None:
            response = await client.put(
                f"/api/v1/activities/segments/{segment_id}/label-confirmation",
                headers=headers,
                json={
                    "segmentVersion": version,
                    "selection": {"kind": "label", "labelId": str(label_id)},
                },
            )
            assert response.status_code == 200

        processor = ProposalProcessor(
            session_factory,
            suggester=CallbackSuggester(label_id, confirm_while_running),
            clock=FakeClock(utc_now()),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await processor.process_candidate(account_id, event_id)
        state = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert state.json()["state"] == "confirmed"
        assert state.json()["selection"]["labelId"] == str(label_id)
        assert state.json()["proposal"] is None
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_confirmation_and_activity_collection_continue_during_example_lookup(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, segment_id, version = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )

        lookup_started = asyncio.Event()
        release_lookup = asyncio.Event()
        original_select = ConfirmedExampleSelector.select

        async def pause_example_lookup(
            selector: ConfirmedExampleSelector,
            db_session: AsyncSession,
            *,
            claim: ProposalClaim,
            labels: tuple[LabelCandidate, ...],
            search: SimilarSearch | None,
            now: datetime,
        ) -> SuggestionInput | RepeatedSelection:
            lookup_started.set()
            await release_lookup.wait()
            return await original_select(
                selector,
                db_session,
                claim=claim,
                labels=labels,
                search=search,
                now=now,
            )

        monkeypatch.setattr(ConfirmedExampleSelector, "select", pause_example_lookup)
        processor = ProposalProcessor(
            session_factory,
            suggester=FixedSuggester(label_id),
            clock=FakeClock(utc_now()),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        task = asyncio.create_task(processor.process_candidate(account_id, event_id))
        await asyncio.wait_for(lookup_started.wait(), timeout=3)
        try:
            confirmation = await asyncio.wait_for(
                client.put(
                    f"/api/v1/activities/segments/{segment_id}/label-confirmation",
                    headers=headers,
                    json={
                        "segmentVersion": version,
                        "selection": {"kind": "label", "labelId": str(label_id)},
                    },
                ),
                timeout=2.5,
            )
            assert confirmation.status_code == 200
            collected = await asyncio.wait_for(
                post_activity(
                    client,
                    headers=headers,
                    json=activity_request(
                        device_id=device.id,
                        sequence=3,
                        observed_at="2026-09-14T00:00:45Z",
                        context=detailed_context("Editor"),
                    ),
                ),
                timeout=2.5,
            )
            assert collected.status_code == 200
        finally:
            release_lookup.set()
            did_process = await task
        assert did_process

        async with session_factory() as session:
            proposal = await session.scalar(
                select(ActivityLabelProposal).where(
                    activity_label_proposals.c.account_id == account_id,
                    activity_label_proposals.c.first_event_id == event_id,
                )
            )
            assert proposal is not None
            assert proposal.status is ActivityLabelProposalStatus.SUPERSEDED
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_projection_change_during_model_call_discards_stale_result(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, segment_id, version = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )

        async def insert_late_observation() -> None:
            late = await post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=3,
                    observed_at="2026-09-14T00:00:15Z",
                    context=detailed_context("Different"),
                ),
            )
            assert late.status_code == 200

        processor = ProposalProcessor(
            session_factory,
            suggester=CallbackSuggester(label_id, insert_late_observation),
            clock=FakeClock(utc_now()),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await processor.process_candidate(account_id, event_id)
        changed = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert changed.status_code == 200
        assert changed.json()["state"] == "pending"
        assert changed.json()["segmentVersion"] != version
        assert changed.json()["proposal"] == {"status": "waiting"}

        next_processor = ProposalProcessor(
            session_factory,
            suggester=FixedSuggester(label_id),
            clock=FakeClock(utc_now()),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await next_processor.process_candidate(account_id, event_id)
        current = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert current.json()["proposal"]["status"] == "ready"
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_expired_worker_lease_cannot_overwrite_newer_proposal(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        (
            account_id,
            device,
            first_label_id,
            second_label_id,
        ) = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, segment_id, _ = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        clock = FakeClock(utc_now())
        blocked = BlockingSuggester(first_label_id)
        first_processor = ProposalProcessor(
            session_factory,
            suggester=blocked,
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        first_task = asyncio.create_task(
            first_processor.process_candidate(account_id, event_id)
        )
        await asyncio.wait_for(blocked.started.wait(), timeout=3)
        processing = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert processing.json()["proposal"] == {"status": "processing"}

        duplicate = FixedSuggester(second_label_id)
        second_processor = ProposalProcessor(
            session_factory,
            suggester=duplicate,
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert not await second_processor.process_candidate(account_id, event_id)
        assert duplicate.inputs == []

        clock.advance(timedelta(minutes=2, seconds=1))
        assert await second_processor.process_candidate(account_id, event_id)
        blocked.release.set()
        assert await first_task
        ready = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert ready.json()["proposal"]["selection"]["labelId"] == str(second_label_id)
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_label_confirmation_enforces_ownership_and_eligibility(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
    acceptance_clock: FakeClock,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        other_account_id, other_device, _, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    other_headers = auth_headers(identity_config, other_account_id)
    account_ids = (account_id, other_account_id)

    async def reject_batch_segment(segment_id: UUID) -> None:
        response = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=other_headers,
            json={
                "items": [
                    {
                        "segmentId": str(segment_id),
                        "segmentVersion": "0" * 64,
                        "selection": {"kind": "unclassified"},
                    }
                ]
            },
        )
        assert response.status_code == 409
        assert response.json()["error"]["status"] == "LABELING_SEGMENT_NOT_LABELABLE"

    try:
        await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=1,
                observed_at="2026-09-14T00:00:00Z",
                context=detailed_context("Detailed"),
            ),
        )
        closed = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=2,
                observed_at="2026-09-14T00:00:30Z",
                context={"kind": "opaque"},
            ),
        )
        assert closed.status_code == 200
        timeline = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14",
            headers=headers,
        )
        detailed_segment = next(
            item
            for item in timeline.json()
            if item["context"].get("kind") == "detailed"
        )
        segment_id = detailed_segment["id"]
        state = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state",
            headers=headers,
        )
        version = state.json()["segmentVersion"]

        unowned = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state",
            headers=other_headers,
        )
        assert unowned.status_code == 404

        archived_at = ARCHIVED_AT
        async with session_factory() as session:
            archived_label = await session.get(Label, coding_id)
            assert archived_label is not None
            archived_label.archived_at = archived_at
            await session.commit()
        archived = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": version,
                "selection": {"kind": "label", "labelId": str(coding_id)},
            },
        )
        assert archived.status_code == 404
        assert archived.json()["error"]["status"] == "LABEL_NOT_AVAILABLE"

        now = utc_now().replace(microsecond=0)
        # The open segment is observed now, so accept it now.
        acceptance_clock.now = utc_now()
        open_segment = await post_activity(
            client,
            headers=other_headers,
            json=activity_request(
                device_id=other_device.id,
                sequence=1,
                observed_at=now.isoformat().replace("+00:00", "Z"),
                context=detailed_context("Open"),
            ),
        )
        assert open_segment.status_code == 200
        acceptance_clock.now = FIXED_ACCEPTED_AT
        open_timeline = await client.get(
            "/api/v1/activities/timeline?date="
            f"{now.astimezone(ZoneInfo('Asia/Seoul')).date().isoformat()}",
            headers=other_headers,
        )
        open_id = open_timeline.json()[0]["id"]
        open_state = await client.get(
            f"/api/v1/activities/segments/{open_id}/label-state",
            headers=other_headers,
        )
        assert open_state.status_code == 409
        assert open_state.json()["error"]["status"] == (
            "LABELING_SEGMENT_NOT_LABELABLE"
        )
        await reject_batch_segment(open_id)

        opaque = await post_activity(
            client,
            headers=other_headers,
            json=activity_request(
                device_id=other_device.id,
                sequence=2,
                observed_at="2026-09-14T00:00:30Z",
                context={"kind": "opaque"},
            ),
        )
        assert opaque.status_code == 200
        opaque_timeline = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14",
            headers=other_headers,
        )
        opaque_id = next(
            item["id"]
            for item in opaque_timeline.json()
            if item.get("context", {}).get("kind") == "opaque"
        )
        opaque_state = await client.get(
            f"/api/v1/activities/segments/{opaque_id}/label-state",
            headers=other_headers,
        )
        assert opaque_state.status_code == 409
        await reject_batch_segment(opaque_id)

        gap = await post_activity(
            client,
            headers=other_headers,
            json=state_change_request(
                device_id=other_device.id,
                sequence=3,
                observed_at="2026-09-14T00:01:00Z",
            ),
        )
        assert gap.status_code == 200
        gap_timeline = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14",
            headers=other_headers,
        )
        gap_id = next(
            item["id"]
            for item in gap_timeline.json()
            if item["segmentType"] == "capture_gap"
        )
        gap_state = await client.get(
            f"/api/v1/activities/segments/{gap_id}/label-state",
            headers=other_headers,
        )
        assert gap_state.status_code == 409
        await reject_batch_segment(gap_id)
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(*account_ids))
            await session.commit()


@pytest.mark.asyncio
async def test_label_timeline_groups_adjacent_segments_with_same_confirmation(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        coding_name = await session.scalar(
            select(label_table.c.display_name).where(label_table.c.id == coding_id)
        )
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        for sequence, observed_at, context in [
            (1, "2026-09-14T00:00:00Z", detailed_context("Editor")),
            (2, "2026-09-14T00:00:30Z", detailed_context("Browser")),
            (3, "2026-09-14T00:01:00Z", {"kind": "opaque"}),
        ]:
            response = await post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=sequence,
                    observed_at=observed_at,
                    context=context,
                ),
            )
            assert response.status_code == 200

        observation_timeline = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14",
            headers=headers,
        )
        assert observation_timeline.status_code == 200
        detailed_segments = [
            segment
            for segment in observation_timeline.json()
            if segment.get("context", {}).get("kind") == "detailed"
        ]
        assert len(detailed_segments) == 2

        segment_versions = []
        for segment in detailed_segments:
            pending = await client.get(
                f"/api/v1/activities/segments/{segment['id']}/label-state",
                headers=headers,
            )
            assert pending.status_code == 200
            segment_versions.append(pending.json()["segmentVersion"])
            confirmed = await client.put(
                f"/api/v1/activities/segments/{segment['id']}/label-confirmation",
                headers=headers,
                json={
                    "segmentVersion": pending.json()["segmentVersion"],
                    "selection": {"kind": "label", "labelId": str(coding_id)},
                },
            )
            assert confirmed.status_code == 200

        response = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )

        assert response.status_code == 200
        group_version = response.json()[0]["groupVersion"]
        assert re.fullmatch(SEGMENT_VERSION_PATTERN, group_version)
        assert response.json() == [
            {
                "itemType": "activity_group",
                "groupVersion": group_version,
                "startedAt": "2026-09-14T00:00:00Z",
                "endedAt": "2026-09-14T00:01:00Z",
                "state": "confirmed",
                "selection": {
                    "kind": "label",
                    "labelId": str(coding_id),
                    "displayName": coding_name,
                },
                "segments": [
                    {
                        "id": segment["id"],
                        "segmentVersion": segment_version,
                        "startedAt": segment["startedAt"],
                        "endedAt": segment["endedAt"],
                        "lastObservedAt": segment["lastObservedAt"],
                        "context": segment["context"],
                    }
                    for segment, segment_version in zip(
                        detailed_segments, segment_versions, strict=True
                    )
                ],
            },
            {
                "itemType": "opaque_activity",
                "id": observation_timeline.json()[2]["id"],
                "startedAt": "2026-09-14T00:01:00Z",
                "endedAt": "2026-09-14T00:01:00Z",
                "lastObservedAt": "2026-09-14T00:01:00Z",
                "context": {"kind": "opaque"},
            },
        ]
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_label_timeline_preserves_state_and_label_boundaries(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, learning_id = await create_account_with_labels(
            session
        )
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        contexts = [
            "Editor",
            "Browser",
            "Terminal",
            "Editor",
            "Browser",
            "Terminal",
            "Notes",
        ]
        observed_at_values = [
            "2026-09-14T00:00:00Z",
            "2026-09-14T00:00:30Z",
            "2026-09-14T00:01:00Z",
            "2026-09-14T00:01:30Z",
            "2026-09-14T00:02:00Z",
            "2026-09-14T00:03:01Z",
            "2026-09-14T00:03:31Z",
        ]
        for sequence, name in enumerate(contexts, start=1):
            response = await post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=sequence,
                    observed_at=observed_at_values[sequence - 1],
                    context=detailed_context(name),
                ),
            )
            assert response.status_code == 200
        opaque = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=8,
                observed_at="2026-09-14T00:04:01Z",
                context={"kind": "opaque"},
            ),
        )
        assert opaque.status_code == 200

        observations = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14",
            headers=headers,
        )
        segments = [
            item
            for item in observations.json()
            if item.get("context", {}).get("kind") == "detailed"
        ]
        assert len(segments) == 7

        for index, segment in enumerate(segments):
            if index in {0, 1, 2, 6}:
                label_id = learning_id if index == 1 else coding_id
                state = await client.get(
                    f"/api/v1/activities/segments/{segment['id']}/label-state",
                    headers=headers,
                )
                confirmed = await client.put(
                    f"/api/v1/activities/segments/{segment['id']}/label-confirmation",
                    headers=headers,
                    json={
                        "segmentVersion": state.json()["segmentVersion"],
                        "selection": (
                            {"kind": "unclassified"}
                            if index == 6
                            else {"kind": "label", "labelId": str(label_id)}
                        ),
                    },
                )
                assert confirmed.status_code == 200

        response = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert [item["itemType"] for item in body] == [
            "activity_group",
            "activity_group",
            "activity_group",
            "activity_group",
            "activity_group",
            "activity_group",
            "opaque_activity",
        ]
        assert [item["state"] for item in body[:6]] == [
            "confirmed",
            "confirmed",
            "confirmed",
            "pending",
            "pending",
            "confirmed",
        ]
        assert [[member["id"] for member in item["segments"]] for item in body[:6]] == [
            [segments[0]["id"]],
            [segments[1]["id"]],
            [segments[2]["id"]],
            [segments[3]["id"], segments[4]["id"]],
            [segments[5]["id"]],
            [segments[6]["id"]],
        ]
        assert body[2]["selection"] == body[0]["selection"]
        assert body[5]["selection"] == {"kind": "unclassified"}
        assert body[3]["endedAt"] < body[4]["startedAt"]
        assert [
            member["context"]["app"]["name"]["value"] for member in body[3]["segments"]
        ] == ["Editor", "Browser"]
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_label_timeline_keeps_zero_duration_order_and_capture_gap_boundary(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        observations = [
            (1, "2026-09-14T00:00:00Z", detailed_context("Editor")),
            (2, "2026-09-14T00:00:30Z", detailed_context("Browser")),
            (3, "2026-09-14T00:00:30Z", detailed_context("Editor")),
        ]
        for sequence, observed_at, context in observations:
            response = await post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=sequence,
                    observed_at=observed_at,
                    context=context,
                ),
            )
            assert response.status_code == 200
        suspended = await post_activity(
            client,
            headers=headers,
            json=state_change_request(
                device_id=device.id,
                sequence=4,
                observed_at="2026-09-14T00:01:00Z",
            ),
        )
        assert suspended.status_code == 200
        resumed = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=5,
                observed_at="2026-09-14T00:02:00Z",
                context=detailed_context("Terminal"),
            ),
        )
        assert resumed.status_code == 200

        observed = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14",
            headers=headers,
        )
        segments = observed.json()
        activities = [
            segment
            for segment in segments
            if segment.get("context", {}).get("kind") == "detailed"
        ]
        assert len(activities) == 4
        for index, segment in enumerate(activities):
            state = await client.get(
                f"/api/v1/activities/segments/{segment['id']}/label-state",
                headers=headers,
            )
            if index == 1:
                confirmation = await client.put(
                    f"/api/v1/activities/segments/{segment['id']}/label-confirmation",
                    headers=headers,
                    json={
                        "segmentVersion": state.json()["segmentVersion"],
                        "selection": {"kind": "unclassified"},
                    },
                )
            else:
                confirmation = await client.put(
                    f"/api/v1/activities/segments/{segment['id']}/label-confirmation",
                    headers=headers,
                    json={
                        "segmentVersion": state.json()["segmentVersion"],
                        "selection": {"kind": "label", "labelId": str(coding_id)},
                    },
                )
            assert confirmation.status_code == 200

        response = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert [item["itemType"] for item in body] == [
            "activity_group",
            "activity_group",
            "activity_group",
            "capture_gap",
            "activity_group",
        ]
        assert [
            member["context"]["app"]["name"]["value"]
            for item in body
            if item["itemType"] == "activity_group"
            for member in item["segments"]
        ] == ["Editor", "Browser", "Editor", "Terminal"]
        assert body[1]["startedAt"] == body[1]["endedAt"]
        assert body[1]["selection"] == {"kind": "unclassified"}
        assert body[0]["selection"] == body[2]["selection"] == body[4]["selection"]
        assert body[3]["startedAt"] == "2026-09-14T00:01:00Z"
        assert body[3]["endedAt"] == "2026-09-14T00:02:00Z"
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_label_timeline_splits_same_label_at_zero_duration_capture_gap(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        requests = [
            activity_request(
                device_id=device.id,
                sequence=1,
                observed_at="2026-09-14T00:00:00Z",
                context=detailed_context("Editor"),
            ),
            state_change_request(
                device_id=device.id,
                sequence=2,
                observed_at="2026-09-14T00:01:00Z",
            ),
            activity_request(
                device_id=device.id,
                sequence=3,
                observed_at="2026-09-14T00:01:00Z",
                context=detailed_context("Editor"),
            ),
            activity_request(
                device_id=device.id,
                sequence=4,
                observed_at="2026-09-14T00:02:00Z",
                context=detailed_context("Browser"),
            ),
        ]
        for request in requests:
            response = await post_activity(client, headers=headers, json=request)
            assert response.status_code == 200

        observed = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14",
            headers=headers,
        )
        assert observed.status_code == 200
        editor_segments = [
            segment
            for segment in observed.json()
            if segment.get("context", {}).get("kind") == "detailed"
            and segment["context"]["app"]["name"]["value"] == "Editor"
        ]
        assert len(editor_segments) == 2
        for segment in editor_segments:
            state = await client.get(
                f"/api/v1/activities/segments/{segment['id']}/label-state",
                headers=headers,
            )
            confirmed = await client.put(
                f"/api/v1/activities/segments/{segment['id']}/label-confirmation",
                headers=headers,
                json={
                    "segmentVersion": state.json()["segmentVersion"],
                    "selection": {"kind": "label", "labelId": str(coding_id)},
                },
            )
            assert confirmed.status_code == 200

        response = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert [item["itemType"] for item in body[:3]] == [
            "activity_group",
            "capture_gap",
            "activity_group",
        ]
        assert [member["id"] for member in body[0]["segments"]] == [
            editor_segments[0]["id"]
        ]
        assert body[1]["startedAt"] == body[1]["endedAt"] == "2026-09-14T00:01:00Z"
        assert [member["id"] for member in body[2]["segments"]] == [
            editor_segments[1]["id"]
        ]
        assert body[0]["selection"] == body[2]["selection"]
        assert body[0]["endedAt"] == body[2]["startedAt"]
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_label_timeline_defaults_to_account_local_today(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session_factory, _ = label_api_client
    fixed_now = datetime(2026, 9, 14, 15, 30, tzinfo=UTC)
    fake_clock = FakeClock(fixed_now)
    monkeypatch.setattr(LABELING.get_label_timeline, "_clock", fake_clock)
    async with session_factory() as session:
        account_id, device, _, _ = await create_account_with_labels(session)
        other_account_id, _, _, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    other_headers = auth_headers(identity_config, other_account_id)
    account_ids = (account_id, other_account_id)
    try:
        for sequence, observed_at, context in [
            (1, "2026-09-14T14:50:00Z", detailed_context("Before midnight")),
            (2, "2026-09-14T15:10:00Z", detailed_context("After midnight")),
            (3, "2026-09-14T15:11:00Z", {"kind": "opaque"}),
        ]:
            response = await post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=sequence,
                    observed_at=observed_at,
                    context=context,
                ),
            )
            assert response.status_code == 200

        today = await client.get(
            "/api/v1/activities/label-timeline",
            headers=headers,
        )
        yesterday = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        future = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-16",
            headers=headers,
        )
        invalid = await client.get(
            "/api/v1/activities/label-timeline?date=not-a-date",
            headers=headers,
        )
        unauthorized = await client.get("/api/v1/activities/label-timeline")
        isolated = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-15",
            headers=other_headers,
        )

        assert today.status_code == yesterday.status_code == future.status_code == 200
        assert today.json()[0]["itemType"] == "activity_group"
        assert today.json()[0]["startedAt"] == "2026-09-14T15:10:00Z"
        assert today.json()[0]["segments"][0]["context"]["app"]["name"]["value"] == (
            "After midnight"
        )
        assert len(yesterday.json()) == 1
        yesterday_group = yesterday.json()[0]
        assert yesterday_group["itemType"] == "activity_group"
        assert yesterday_group["startedAt"] == "2026-09-14T14:50:00Z"
        assert yesterday_group["state"] == "pending"
        assert yesterday_group["selection"] is None
        assert len(yesterday_group["segments"]) == 1
        assert yesterday_group["segments"][0]["context"] == detailed_context(
            "Before midnight"
        )
        assert future.json() == []
        assert invalid.status_code == 422
        assert invalid.json()["error"]["status"] == "INVALID_ARGUMENT"
        assert unauthorized.status_code == 401
        assert unauthorized.json()["error"]["status"] == "AUTH_INVALID_ACCESS_TOKEN"
        assert isolated.status_code == 200
        assert isolated.json() == []
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(*account_ids))
            await session.commit()


@pytest.mark.asyncio
async def test_label_timeline_returns_open_detailed_activity_separately(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
    acceptance_clock: FakeClock,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, _, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        observed_at = (
            utc_now().isoformat(timespec="microseconds").replace("+00:00", "Z")
        )
        acceptance_clock.now = utc_now()
        created = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=1,
                observed_at=observed_at,
                context=detailed_context("Current editor"),
            ),
        )
        assert created.status_code == 200

        response = await client.get(
            "/api/v1/activities/label-timeline",
            headers=headers,
        )
        assert response.status_code == 200
        assert len(response.json()) == 1
        assert response.json()[0]["itemType"] == "in_progress_activity"
        assert response.json()[0]["endedAt"] is None
        assert response.json()[0]["context"] == detailed_context("Current editor")
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_label_timeline_reopens_confirmation_after_late_observation(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()

    headers = auth_headers(identity_config, account_id)
    try:
        for sequence, observed_at, context in [
            (1, "2026-09-14T00:00:00Z", detailed_context("Editor")),
            (2, "2026-09-14T00:00:30Z", detailed_context("Browser")),
            (3, "2026-09-14T00:01:00Z", {"kind": "opaque"}),
        ]:
            response = await post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=sequence,
                    observed_at=observed_at,
                    context=context,
                ),
            )
            assert response.status_code == 200

        observed = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14",
            headers=headers,
        )
        first_segment = next(
            segment
            for segment in observed.json()
            if segment.get("context", {}).get("app", {}).get("name", {}).get("value")
            == "Editor"
        )
        state = await client.get(
            f"/api/v1/activities/segments/{first_segment['id']}/label-state",
            headers=headers,
        )
        old_version = state.json()["segmentVersion"]
        confirmation = await client.put(
            f"/api/v1/activities/segments/{first_segment['id']}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": old_version,
                "selection": {"kind": "label", "labelId": str(coding_id)},
            },
        )
        assert confirmation.status_code == 200

        label_change = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        assert label_change.json()[0]["state"] == "confirmed"

        late = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=4,
                observed_at="2026-09-14T00:00:15Z",
                context=detailed_context("Editor"),
            ),
        )
        assert late.status_code == 200

        current = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14",
            headers=headers,
        )
        assert current.status_code == 200
        assert current.json()[0]["state"] == "pending"
        assert len(current.json()[0]["segments"]) == 2
        assert current.json()[0]["segments"][0]["segmentVersion"] != old_version
        assert current.json()[0]["segments"][0]["context"] == detailed_context("Editor")
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_projection_version_invalidates_only_changed_segments(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)

    try:
        for sequence, observed_at, context in (
            (1, "2026-09-14T00:00:00Z", detailed_context("First")),
            (2, "2026-09-14T00:00:30Z", {"kind": "opaque"}),
        ):
            response = await post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=sequence,
                    observed_at=observed_at,
                    context=context,
                ),
            )
            assert response.status_code == 200
        timeline = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14",
            headers=headers,
        )
        detailed_segment = next(
            item
            for item in timeline.json()
            if item["context"].get("kind") == "detailed"
        )
        segment_id = detailed_segment["id"]
        before = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state",
            headers=headers,
        )
        old_version = before.json()["segmentVersion"]
        confirmed = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": old_version,
                "selection": {"kind": "label", "labelId": str(coding_id)},
            },
        )
        assert confirmed.status_code == 200

        late = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=3,
                observed_at="2026-09-14T00:00:15Z",
                context=detailed_context("Late different context"),
            ),
        )
        assert late.status_code == 200
        changed = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state",
            headers=headers,
        )
        assert changed.status_code == 200
        assert changed.json()["state"] == "pending"
        assert changed.json()["segmentVersion"] != old_version

        stale = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": old_version,
                "selection": {"kind": "unclassified"},
            },
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["status"] == "LABELING_SEGMENT_CHANGED"
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_projection_version_survives_same_result_recalculation(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)

    try:
        for sequence, observed_at, context in (
            (1, "2026-09-14T00:00:00Z", detailed_context("Same")),
            (2, "2026-09-14T00:00:30Z", detailed_context("Same")),
            (3, "2026-09-14T00:01:00Z", {"kind": "opaque"}),
        ):
            response = await post_activity(
                client,
                headers=headers,
                json=activity_request(
                    device_id=device.id,
                    sequence=sequence,
                    observed_at=observed_at,
                    context=context,
                ),
            )
            assert response.status_code == 200
        timeline = await client.get(
            "/api/v1/activities/timeline?date=2026-09-14",
            headers=headers,
        )
        detailed_segment = next(
            item
            for item in timeline.json()
            if item["context"].get("kind") == "detailed"
        )
        segment_id = detailed_segment["id"]
        before = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state",
            headers=headers,
        )
        old_version = before.json()["segmentVersion"]
        confirmed = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": old_version,
                "selection": {"kind": "label", "labelId": str(coding_id)},
            },
        )
        assert confirmed.status_code == 200

        late = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=4,
                observed_at="2026-09-14T00:00:15Z",
                context=detailed_context("Same"),
            ),
        )
        assert late.status_code == 200
        after = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state",
            headers=headers,
        )
        assert after.status_code == 200
        assert after.json()["state"] == "confirmed"
        assert after.json()["segmentVersion"] == old_version
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("unavailable", ["foreign", "archived"])
async def test_new_label_selection_rejects_foreign_and_archived_catalog_labels(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
    batch: bool,
    unavailable: str,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, own_label_id, _ = await create_account_with_labels(session)
        other_id, _, foreign_label_id, _ = await create_account_with_labels(session)
        if unavailable == "archived":
            label = await session.get(Label, own_label_id)
            assert label is not None
            label.archived_at = ARCHIVED_AT
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    label_id = foreign_label_id if unavailable == "foreign" else own_label_id
    try:
        _, segment_id, version = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        selection = {"kind": "label", "labelId": str(label_id)}
        if batch:
            response = await client.post(
                "/api/v1/activities/label-confirmations",
                headers=headers,
                json={
                    "items": [
                        {
                            "segmentId": segment_id,
                            "segmentVersion": version,
                            "selection": selection,
                        }
                    ]
                },
            )
        else:
            response = await client.put(
                f"/api/v1/activities/segments/{segment_id}/label-confirmation",
                headers=headers,
                json={"segmentVersion": version, "selection": selection},
            )
        assert response.status_code == 404
        assert response.json()["error"]["status"] == "LABEL_NOT_AVAILABLE"
        state = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert state.status_code == 200
        assert state.json()["state"] == "pending"
    finally:
        async with session_factory() as session, session.begin():
            await session.execute(delete_accounts(account_id, other_id))


@pytest.mark.asyncio
async def test_past_confirmation_keeps_archived_label_and_displays_current_name(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        _, segment_id, version = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        selection = {"kind": "label", "labelId": str(label_id)}
        confirmed = await client.put(
            f"/api/v1/activities/segments/{segment_id}/label-confirmation",
            headers=headers,
            json={"segmentVersion": version, "selection": selection},
        )
        assert confirmed.status_code == 200
        async with session_factory() as session, session.begin():
            label = await session.get(Label, label_id)
            assert label is not None
            label.display_name = "개발 작업"
            label.archived_at = ARCHIVED_AT

        state = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert state.status_code == 200
        assert state.json() == confirmed.json()
        timeline = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14", headers=headers
        )
        assert timeline.status_code == 200
        assert timeline.json()[0]["selection"] == {
            **selection,
            "displayName": "개발 작업",
        }
        retried = await client.post(
            "/api/v1/activities/label-confirmations",
            headers=headers,
            json={
                "items": [
                    {
                        "segmentId": segment_id,
                        "segmentVersion": version,
                        "selection": selection,
                    }
                ]
            },
        )
        assert retried.status_code == 200
        assert retried.json()["items"] == [confirmed.json()]
        catalog = await client.get("/api/v1/labels", headers=headers)
        assert catalog.status_code == 200
        archived = next(item for item in catalog.json() if item["id"] == str(label_id))
        assert archived["displayName"] == "개발 작업"
        assert archived["archivedAt"] is not None
    finally:
        async with session_factory() as session, session.begin():
            await session.execute(delete_accounts(account_id))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "suggestion", ["active", "foreign", "archived", "archived_during_call"]
)
async def test_worker_uses_owned_active_catalog_and_revalidates_suggestion(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
    suggestion: str,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, archived_id, active_id = await create_account_with_labels(
            session
        )
        other_id, _, foreign_id, _ = await create_account_with_labels(session)
        archived_label = await session.get(Label, archived_id)
        assert archived_label is not None
        archived_label.archived_at = ARCHIVED_AT
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, segment_id, _ = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        catalog = await client.get("/api/v1/labels", headers=headers)
        assert catalog.status_code == 200
        expected_active_ids = {
            UUID(label["id"]) for label in catalog.json() if label["archivedAt"] is None
        }
        selected_id = {
            "active": active_id,
            "foreign": foreign_id,
            "archived": archived_id,
            "archived_during_call": active_id,
        }[suggestion]
        suggester: FixedSuggester = FixedSuggester(selected_id)
        if suggestion == "archived_during_call":

            async def archive_selected_label() -> None:
                async with session_factory() as session, session.begin():
                    label = await session.get(Label, active_id)
                    assert label is not None
                    label.archived_at = ARCHIVED_AT

            suggester = CallbackSuggester(selected_id, archive_selected_label)
        processor = ProposalProcessor(
            session_factory,
            suggester=suggester,
            clock=FakeClock(utc_now()),
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        )
        assert await processor.process_candidate(account_id, event_id)

        assert {label.label_id for label in suggester.inputs[0].labels} == (
            expected_active_ids
        )
        assert [label.display_name for label in suggester.inputs[0].labels] == [
            "소통",
            "쇼핑",
            "여가",
            "학습",
        ]
        state = await client.get(
            f"/api/v1/activities/segments/{segment_id}/label-state", headers=headers
        )
        assert state.status_code == 200
        assert state.json()["state"] == "pending"
        if suggestion == "active":
            assert state.json()["proposal"]["status"] == "ready"
            assert state.json()["proposal"]["selection"] == {
                "kind": "label",
                "labelId": str(active_id),
            }
        else:
            assert state.json()["proposal"]["status"] == "failed"
            assert "selection" not in state.json()["proposal"]
    finally:
        async with session_factory() as session, session.begin():
            await session.execute(delete_accounts(account_id, other_id))


def label_proposals(suggester: LabelSuggester, clock: Clock) -> LabelProposals:
    return Labeling(
        accounts=create_account_directory(),
        labels=create_label_catalog(),
        timeline=create_observation_timeline(),
        dispatcher=EventDispatcher(),
        clock=clock,
    ).label_proposals(suggester, FailingEmbedder())


@pytest.mark.asyncio
async def test_job_sweep_proposes_every_candidate_in_one_session(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        records = [
            await upload_closed_detail(
                client,
                headers=headers,
                device_id=device.id,
                sequence=index * 2 + 1,
                started_at=f"2026-09-14T00:{index:02d}:00Z",
                ended_at=f"2026-09-14T00:{index:02d}:30Z",
                name=f"Editor {index}",
            )
            for index in range(3)
        ]
        _, confirmed_segment_id, confirmed_version = records[0]
        confirmation = await client.put(
            f"/api/v1/activities/segments/{confirmed_segment_id}/label-confirmation",
            headers=headers,
            json={
                "segmentVersion": confirmed_version,
                "selection": {"kind": "unclassified"},
            },
        )
        assert confirmation.status_code == 200

        suggester = FixedSuggester(label_id)
        sweep = label_proposals(suggester, FakeClock(utc_now())).sweep_label_proposals
        async with session_factory() as db_session:
            processed = await sweep.execute(db_session, max_scanned=2)
            assert await sweep.execute(db_session, max_scanned=2) == 0

        async with session_factory() as session:
            proposals = (
                await session.scalars(
                    select(ActivityLabelProposal).where(
                        activity_label_proposals.c.account_id == account_id
                    )
                )
            ).all()
        assert processed >= 2
        assert {proposal.first_event_id for proposal in proposals} == {
            records[1][0],
            records[2][0],
        }
        assert all(
            proposal.status is ActivityLabelProposalStatus.READY
            for proposal in proposals
        )
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_job_sweep_sends_no_segment_of_a_deleted_account_to_the_model(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    """#398 TC-8: A is deleted after uploading; the sweep asks the model only
    for B's segment and adds no proposal row for A."""
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        deleted_id, deleted_device, _, _ = await create_account_with_labels(session)
        active_id, active_device, label_id, _ = await create_account_with_labels(
            session
        )
        await session.commit()
    deleted_name, active_name = f"Deleted {uuid4()}", f"Active {uuid4()}"
    try:
        for account_id, device, name in (
            (deleted_id, deleted_device, deleted_name),
            (active_id, active_device, active_name),
        ):
            await upload_closed_detail(
                client,
                headers=auth_headers(identity_config, account_id),
                device_id=device.id,
                sequence=1,
                started_at="2026-09-14T00:00:00Z",
                ended_at="2026-09-14T00:00:30Z",
                name=name,
            )
        async with session_factory() as session:
            await session.execute(
                update(accounts)
                .where(accounts.c.id == deleted_id)
                .values(deleted_at=utc_now())
            )
            await session.commit()
        before = await proposal_count(session_factory, deleted_id)

        suggester = FixedSuggester(label_id)
        sweep = label_proposals(suggester, FakeClock(utc_now())).sweep_label_proposals
        async with session_factory() as db_session:
            await sweep.execute(db_session)

        activities = [request.activity for request in suggester.inputs]
        assert not any(deleted_name in activity for activity in activities)
        assert any(active_name in activity for activity in activities)
        assert await proposal_count(session_factory, deleted_id) == before
        assert await proposal_count(session_factory, active_id) == 1
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(deleted_id, active_id))
            await session.commit()


async def proposal_count(
    session_factory: async_sessionmaker[AsyncSession], account_id: UUID
) -> int:
    async with session_factory() as session:
        return (
            await session.scalar(
                select(func.count())
                .select_from(activity_label_proposals)
                .where(activity_label_proposals.c.account_id == account_id)
            )
            or 0
        )


@pytest.mark.asyncio
async def test_propose_label_reads_current_rows_on_a_reused_session(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, label_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    try:
        event_id, _, _ = await upload_closed_detail(
            client,
            headers=headers,
            device_id=device.id,
            sequence=1,
            started_at="2026-09-14T00:00:00Z",
            ended_at="2026-09-14T00:00:30Z",
            name="Editor",
        )
        clock = FakeClock(datetime(2026, 9, 14, 1, tzinfo=UTC))
        failing = label_proposals(FailingSuggester(), clock).propose_label
        suggester = FixedSuggester(label_id)
        propose = label_proposals(suggester, clock).propose_label
        async with session_factory() as db_session:
            assert await failing.execute(
                db_session, account_id=account_id, first_event_id=event_id
            )
            # The session still holds the failed proposal it just wrote.
            async with session_factory() as other, other.begin():
                await other.execute(
                    text(
                        "UPDATE activity_label_proposals SET status = 'superseded' "
                        "WHERE account_id = :account_id"
                    ),
                    {"account_id": account_id},
                )
            clock.advance(timedelta(minutes=2))

            assert not await propose.execute(
                db_session, account_id=account_id, first_event_id=event_id
            )
        assert suggester.inputs == []
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


@pytest.mark.asyncio
async def test_activity_is_labelable_only_after_in_progress_window(
    label_api_client: tuple[
        httpx2.AsyncClient, async_sessionmaker[AsyncSession], FastAPI
    ],
    identity_config: IdentityConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session_factory, _ = label_api_client
    async with session_factory() as session:
        account_id, device, coding_id, _ = await create_account_with_labels(session)
        await session.commit()
    headers = auth_headers(identity_config, account_id)
    observed_at = datetime(2026, 9, 14, tzinfo=UTC)
    clock = FakeClock(observed_at)
    pin_api_clocks(monkeypatch, clock)
    suggester = FixedSuggester(coding_id)
    scanner = ProposalScanner(
        session_factory,
        ProposalProcessor(
            session_factory,
            suggester=suggester,
            clock=clock,
            labels=create_label_catalog(),
            timeline=create_observation_timeline(),
        ),
        clock=clock,
        timeline=create_observation_timeline(),
    )

    async def label_timeline_item() -> dict[str, Any]:
        response = await client.get(
            "/api/v1/activities/label-timeline?date=2026-09-14", headers=headers
        )
        assert response.status_code == 200
        (item,) = response.json()
        return item

    try:
        uploaded = await post_activity(
            client,
            headers=headers,
            json=activity_request(
                device_id=device.id,
                sequence=1,
                observed_at="2026-09-14T00:00:00Z",
                context=detailed_context("Editor"),
            ),
        )
        assert uploaded.status_code == 200

        for silence in (
            timedelta(seconds=60, microseconds=1),
            timedelta(seconds=120),
        ):
            clock.now = observed_at + silence
            item = await label_timeline_item()
            assert item["itemType"] == "in_progress_activity"
            segment_url = f"/api/v1/activities/segments/{item['id']}"
            state = await client.get(f"{segment_url}/label-state", headers=headers)
            confirmed = await client.put(
                f"{segment_url}/label-confirmation",
                headers=headers,
                json={
                    "segmentVersion": "0" * 64,
                    "selection": {"kind": "unclassified"},
                },
            )
            for response in (state, confirmed):
                assert response.status_code == 409
                assert response.json()["error"]["status"] == (
                    "LABELING_SEGMENT_NOT_LABELABLE"
                )
            assert await scanner.run_once() == 0
            assert suggester.inputs == []

        clock.now = observed_at + timedelta(seconds=120, microseconds=1)
        group = await label_timeline_item()
        assert (group["itemType"], group["state"]) == ("activity_group", "pending")
        assert await scanner.run_once() == 1
        (segment,) = group["segments"]
        state = await client.get(
            f"/api/v1/activities/segments/{segment['id']}/label-state",
            headers=headers,
        )
        assert state.status_code == 200
        assert state.json()["proposal"]["status"] == "ready"
        assert len(suggester.inputs) == 1
    finally:
        async with session_factory() as session:
            await session.execute(delete_accounts(account_id))
            await session.commit()


def pin_api_clocks(monkeypatch: pytest.MonkeyPatch, clock: FakeClock) -> None:
    """Make the API's record storage, label reads and confirmation read `clock`."""
    pin_acceptance_clock(
        monkeypatch,
        OBSERVATION_ACCEPTANCE.accept_activity_batch,
        OBSERVATION_ACCEPTANCE.process_legacy_activity_batch,
        clock=clock,
    )
    for reader in (
        OBSERVATION_ACCEPTANCE.process_legacy_activity_batch._processor,
        LABELING.get_label_timeline,
        LABELING.get_segment_label_state,
        LABELING.confirm_segment_label,
    ):
        monkeypatch.setattr(reader, "_clock", clock)

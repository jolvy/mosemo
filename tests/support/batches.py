"""Batch processing for DB feature regressions, without Kafka or a consumer."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast
from unittest.mock import AsyncMock, create_autospec, sentinel
from uuid import UUID, uuid4

import httpx2
import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mosemo.entrypoints.api.activity_batches import (
    compose_messaging_app,
    get_batch_publisher,
)
from mosemo.entrypoints.api.config import ApiConfig
from mosemo.entrypoints.api.exception_handlers import register_exception_handlers
from mosemo.observation.application.acceptance import AcceptanceClock
from mosemo.observation.application.activities import GetObservationTimeline
from mosemo.observation.application.batches import (
    AcceptActivityBatch,
    ProcessLegacyActivityBatch,
    TerminalBatchError,
)
from mosemo.observation.domain.activities import ActivityBatchReceipt
from mosemo.observation.infrastructure.tables import activity_batch_receipts
from mosemo.observation.presentation.activities.router import create_router
from mosemo.observation.presentation.activities.schemas import ActivityBatchRequest
from mosemo.observation.presentation.messages import ActivityRegistrationRequested
from mosemo.platform.clock import utc_now
from mosemo.platform.messaging.config import BatchDeliveryConfig
from mosemo.platform.providers import get_session
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.presentation.current_account import get_current_account
from tests.support.acceptance import FIXED_ACCEPTED_AT
from tests.support.clock import FakeClock
from tests.support.identity import (
    current_account_provider,
    issue_access_token,
)


class AcceptedBatches:
    """Stands in for Kafka delivery: keeps what the accept route publishes."""

    def __init__(self) -> None:
        self.batches: dict[UUID, tuple[UUID, ActivityBatchRequest]] = {}

    async def is_reachable(self) -> bool:
        return True

    async def publish(self, account_id: UUID, batch: ActivityBatchRequest) -> None:
        self.batches[batch.batch_id] = (account_id, batch)


class BatchClient(httpx2.AsyncClient):
    api: FastAPI
    session_factory: async_sessionmaker[AsyncSession]
    accepted: AcceptedBatches


@asynccontextmanager
async def batch_client(
    api: FastAPI, factory: async_sessionmaker[AsyncSession]
) -> AsyncIterator[BatchClient]:
    app = compose_messaging_app(api, BatchDeliveryConfig(enabled=False))
    accepted = AcceptedBatches()
    app.dependency_overrides[get_batch_publisher] = lambda: accepted
    async with (
        LifespanManager(app) as manager,
        BatchClient(
            transport=httpx2.ASGITransport(app=manager.app),
            base_url="http://testserver",
        ) as client,
    ):
        client.api = app
        client.session_factory = factory
        client.accepted = accepted
        yield client


async def receipt_for(
    client: httpx2.AsyncClient, response: httpx2.Response
) -> ActivityBatchReceipt:
    test_client = cast(BatchClient, client)
    async with test_client.session_factory() as session:
        receipt = await session.scalar(
            select(ActivityBatchReceipt).where(
                activity_batch_receipts.c.batch_id == UUID(response.json()["batchId"])
            )
        )
    assert receipt is not None
    return receipt


async def process_batch(
    factory: async_sessionmaker[AsyncSession],
    account_id: UUID,
    batch: dict[str, Any] | ActivityBatchRequest,
) -> list[dict[str, str]]:
    """Process a batch in a fresh session with the API's `ProcessActivityBatch`,
    the use case the Consumer runs. Acceptance checks are not repeated.
    """
    from mosemo.entrypoints.api.contexts import OBSERVATION

    message = ActivityRegistrationRequested.from_batch(
        account_id, ActivityBatchRequest.model_validate(batch)
    )
    async with factory() as db_session:
        return await OBSERVATION.process_activity_batch.execute(
            db_session, account_id=account_id, batch=message.to_activity_batch()
        )


async def post_activity(
    client: httpx2.AsyncClient,
    *,
    headers: dict[str, str],
    json: dict[str, Any],
    batch_id: UUID | None = None,
    expected_result: str | None = None,
    expected_failure: str | None = None,
) -> httpx2.Response:
    """Send one record through the accept route, then process it if accepted.

    A processed batch is answered with 200 and its record results. A rejected
    request returns the accept route's response. `expected_failure` names the
    error processing skips an accepted batch with; the response stays 202.
    """
    test_client = cast(BatchClient, client)
    batch_id = batch_id or uuid4()
    batch = {
        "batchId": str(batch_id),
        "deviceId": json["deviceId"],
        "records": [{key: value for key, value in json.items() if key != "deviceId"}],
    }
    response = await client.post(
        "/api/v1/activities/batches", headers=headers, json=batch
    )
    if response.status_code != 202:
        assert expected_failure is None, response.text
        return response
    account_id, accepted = test_client.accepted.batches.pop(batch_id)
    if expected_failure is not None:
        with pytest.raises(TerminalBatchError, match=expected_failure):
            await process_batch(test_client.session_factory, account_id, accepted)
        return response
    results = await process_batch(test_client.session_factory, account_id, accepted)
    processed = httpx2.Response(
        200,
        json={"batchId": str(batch_id), "status": "processed", "results": results},
    )
    receipt = await receipt_for(client, processed)
    assert receipt.results[0]["eventId"] == json["eventId"]
    assert receipt.results[0]["status"] in (
        {expected_result} if expected_result else {"stored", "duplicate"}
    )
    return processed


def make_app(api_config: ApiConfig, *, acceptance_clock: Clock | None = None):
    """An activities API on mocked devices; by default it accepts the shared
    fixed test records (`FIXED_ACCEPTED_AT`).
    """
    acceptance = AcceptanceClock(
        clock=acceptance_clock or FakeClock(FIXED_ACCEPTED_AT), outage=None
    )
    identity_config = api_config.identity()
    api = FastAPI()
    accounts = AsyncMock()
    devices = AsyncMock()
    api.include_router(
        create_router(
            accept_activity_batch=AcceptActivityBatch(
                accounts=accounts, devices=devices, acceptance_clock=acceptance
            ),
            process_legacy_activity_batch=ProcessLegacyActivityBatch(
                accounts=accounts,
                devices=devices,
                dispatcher=EventDispatcher(),
                clock=utc_now,
                acceptance_clock=acceptance,
            ),
            get_observation_timeline=create_autospec(
                GetObservationTimeline, instance=True
            ),
            get_batch_publisher=get_batch_publisher,
        ),
        prefix="/api/v1",
    )
    register_exception_handlers(api)
    api.dependency_overrides[get_session] = lambda: sentinel.db_session
    api.dependency_overrides[get_current_account] = current_account_provider(
        identity_config
    )
    app = compose_messaging_app(api, api_config.batch_delivery)
    account_id = uuid4()
    headers = {
        "Authorization": "Bearer "
        + issue_access_token(identity_config, account_id, utc_now())
    }
    return app, devices, account_id, headers

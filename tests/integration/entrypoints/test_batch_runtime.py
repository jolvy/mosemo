import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI

from mosemo.entrypoints.api.activity_batches import compose_messaging_app
from mosemo.platform.messaging.config import BatchDeliveryConfig
from tests.support.batches import make_app
from tests.support.observation import activity_request as payload
from tests.support.use_cases import record_transactions


@pytest.fixture(autouse=True)
def no_database_transactions(monkeypatch: pytest.MonkeyPatch) -> None:
    # The device check runs on the mocked directory; no database is involved.
    record_transactions(
        monkeypatch, "mosemo.observation.application.batches", "read_snapshot"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "startup", "shutdown", "cancel"])
async def test_api_lifecycle_closes_producer_and_preserves_inner_state(
    monkeypatch, failure
):
    events = []

    @asynccontextmanager
    async def inner(api):
        events.append("inner-start")
        try:
            yield {"http_client": "preserved"}
        finally:
            events.append("inner-stop")
            if failure == "shutdown":
                raise RuntimeError("shutdown")

    producer = AsyncMock()
    if failure == "startup":
        producer.start.side_effect = RuntimeError("startup")
    constructor = Mock(return_value=producer)
    monkeypatch.setattr("mosemo.platform.messaging.runtime.KafkaBroker", constructor)
    config = BatchDeliveryConfig(bootstrap_servers="test:9092", topic="custom")
    app = compose_messaging_app(FastAPI(lifespan=inner), config)
    try:
        async with app.router.lifespan_context(app) as state:
            assert state is not None
            assert state["http_client"] == "preserved"
            assert app.state.batch_publisher.publisher.topic == "custom"
            producer.start.assert_awaited_once()
            if failure == "cancel":
                raise asyncio.CancelledError
    except RuntimeError, asyncio.CancelledError:
        assert failure is not None
    else:
        assert failure is None
    assert app.state.batch_publisher is None
    producer.stop.assert_awaited_once()
    constructor.assert_called_once_with(
        "test:9092", logger=None, acks=1, compression_type="zstd"
    )
    assert events == ["inner-start", "inner-stop"]


@pytest.mark.asyncio
async def test_cancel_during_producer_start_closes_connection(monkeypatch):
    producer = AsyncMock()
    entered = asyncio.Event()

    async def held():
        entered.set()
        await asyncio.Event().wait()

    producer.start.side_effect = held
    monkeypatch.setattr(
        "mosemo.platform.messaging.runtime.KafkaBroker", Mock(return_value=producer)
    )
    app = compose_messaging_app(FastAPI(), BatchDeliveryConfig())

    async def run():
        async with app.router.lifespan_context(app):
            pytest.fail("startup must not complete")

    pending = asyncio.create_task(run())
    await asyncio.wait_for(entered.wait(), 1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    producer.stop.assert_awaited_once()
    assert app.state.batch_publisher is None


@pytest.mark.asyncio
async def test_disabled_publication_still_runs_api_lifecycle(api_config, monkeypatch):
    api_config.batch_delivery.enabled = False
    app, _, _, headers = make_app(api_config)
    constructor = Mock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr("mosemo.platform.messaging.runtime.KafkaBroker", constructor)
    async with (
        LifespanManager(app) as manager,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=manager.app), base_url="http://test"
        ) as client,
    ):
        response = await client.post(
            "/api/v1/activities/batches", headers=headers, json=payload()
        )
        assert response.status_code == 503
        assert response.headers["retry-after"] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["connection", "timeout"])
async def test_http_maps_publisher_failure_to_retryable_503(api_config, failure):
    from aiokafka.errors import KafkaConnectionError

    from mosemo.entrypoints.api.activity_batches import ActivityBatchPublisher
    from mosemo.platform.messaging.publisher import KafkaPublisher

    app, _, _, headers = make_app(api_config)
    producer = AsyncMock()
    cleaned = asyncio.Event()

    async def stalled(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    producer.publish.side_effect = (
        KafkaConnectionError() if failure == "connection" else stalled
    )
    app.state.batch_publisher = ActivityBatchPublisher(
        KafkaPublisher(producer, topic="test", acknowledgment_timeout=0.02),
        bootstrap_servers="localhost:9092",
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await asyncio.wait_for(
            client.post("/api/v1/activities/batches", headers=headers, json=payload()),
            1,
        )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json()["error"]["status"] == "ACTIVITY_DELIVERY_UNAVAILABLE"
    if failure == "timeout":
        assert cleaned.is_set()

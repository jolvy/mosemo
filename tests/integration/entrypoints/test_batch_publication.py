import asyncio
import json
from unittest.mock import AsyncMock

import httpx2
import pytest
from asgi_lifespan import LifespanManager

from mosemo.observation.application.batches import ActivityBatchProcessor
from mosemo.observation.presentation.messages import ActivityRegistrationRequested
from mosemo.platform.messaging.kafka_compat import BatchPartition
from mosemo.platform.messaging.runtime import kafka_answers
from tests.support.batches import make_app
from tests.support.kafka import capture_records, stored_codecs
from tests.support.observation import activity_request
from tests.support.use_cases import record_transactions


@pytest.mark.asyncio
@pytest.mark.parametrize("maximum_body", [False, True])
async def test_http_waits_for_real_publication_ack_without_running_db_processing(
    integration_kafka, integration_kafka_broker, api_config, monkeypatch, maximum_body
):
    api_config.batch_delivery = integration_kafka.config
    # make_app checks devices on a mocked directory, without a database.
    record_transactions(
        monkeypatch, "mosemo.observation.application.batches", "read_snapshot"
    )
    app, _, owner, headers = make_app(api_config)
    process = AsyncMock(side_effect=AssertionError("API must not run consumer"))
    monkeypatch.setattr(ActivityBatchProcessor, "process", process)
    payload = activity_request()
    payload["records"][0]["observedAt"] = "2026-09-14T00:00:00.123456Z"
    if maximum_body:
        payload["records"][0]["context"] = {
            "kind": "detailed",
            "app": {
                "bundleId": {"status": "absent"},
                "name": {"status": "captured", "value": "가" * 170_000},
            },
            "window": {"status": "absent"},
            "web": {"kind": "not_applicable"},
        }
    body = json.dumps(payload, ensure_ascii=False).encode()
    if maximum_body:
        body += b" " * (512 * 1024 - len(body))
        assert len(body) == 512 * 1024
    headers |= {"Content-Type": "application/json"}
    entered, release, acknowledged = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async with capture_records(api_config.batch_delivery) as consumer:
        async with (
            LifespanManager(app) as manager,
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=manager.app), base_url="http://test"
            ) as client,
        ):
            producer = app.state.batch_publisher.publisher.broker
            real_send = producer.publish

            async def held_send(*args, **kwargs):
                entered.set()
                await release.wait()
                metadata = await real_send(*args, **kwargs)
                acknowledged.set()
                return metadata

            monkeypatch.setattr(producer, "publish", held_send)
            pending = asyncio.create_task(
                client.post("/api/v1/activities/batches", headers=headers, content=body)
            )
            try:
                await asyncio.wait_for(entered.wait(), 3)
                assert not pending.done()
                assert not acknowledged.is_set()
            finally:
                release.set()
            response = await asyncio.wait_for(pending, 10)
            assert acknowledged.is_set()
            assert response.status_code == 202
            assert response.json() == {
                "batchId": payload["batchId"],
                "status": "accepted",
            }
            record = await asyncio.wait_for(consumer.get(), 10)
            assert record.value is not None
            partition = BatchPartition(
                api_config.batch_delivery.topic, record.partition
            )
            assert stored_codecs(integration_kafka_broker, partition) == ["zstd"]
            message = ActivityRegistrationRequested.model_validate_json(record.value)
            assert message.account_id == owner
            assert record.key == str(owner).encode()
            assert not any(
                key.lower() in {"accountid", "x-account-id", "account-id"}
                for key, _ in record.headers
            )
            assert json.loads(record.value) == payload | {
                "accountId": str(owner),
                "records": [
                    r.model_dump(mode="json", by_alias=True) for r in message.records
                ],
            }
            assert message.records[0].observed_at.microsecond == 123456
            process.assert_not_called()
        assert app.state.batch_publisher is None


@pytest.mark.asyncio
async def test_kafka_outage_turns_the_acceptance_window_rejection_into_503(
    integration_kafka, integration_kafka_broker, api_config, monkeypatch
):
    api_config.batch_delivery = integration_kafka.config
    record_transactions(
        monkeypatch, "mosemo.observation.application.batches", "read_snapshot"
    )
    app, _, _, headers = make_app(api_config)
    old = activity_request()
    old["records"][0]["observedAt"] = "2026-09-10T00:00:00Z"
    container = integration_kafka_broker.get_wrapped_container()
    url = "/api/v1/activities/batches"
    async with (
        LifespanManager(app) as manager,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=manager.app),
            base_url="http://test",
            timeout=15,
        ) as client,
    ):
        # The producer and its topic metadata are cached from here on.
        first = await client.post(url, headers=headers, json=activity_request())
        assert first.status_code == 202
        container.pause()
        try:
            unavailable = await client.post(url, headers=headers, json=old)
        finally:
            container.unpause()
        rejected = await client.post(url, headers=headers, json=old)

    assert unavailable.status_code == 503
    assert unavailable.headers["retry-after"] == "1"
    assert unavailable.json()["error"]["status"] == "ACTIVITY_DELIVERY_UNAVAILABLE"
    assert rejected.status_code == 422
    assert rejected.json()["error"]["status"] == (
        "ACTIVITY_RECORD_OUTSIDE_ACCEPTANCE_WINDOW"
    )
    ends = await integration_kafka.admin.end_offsets(integration_kafka.config.topic)
    assert sum(ends.values()) == 1


@pytest.mark.asyncio
async def test_kafka_outage_check_fails_and_closes_each_new_silent_connection():
    opened, closed = [], []

    async def stay_silent(reader, writer):
        opened.append(writer)
        # Reads the requests without ever answering until the client closes.
        while await reader.read(1024):
            pass
        closed.append(writer)
        writer.close()

    server = await asyncio.start_server(stay_silent, "127.0.0.1", 0)
    async with server:
        address = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
        for checks in (1, 2):
            assert await asyncio.wait_for(kafka_answers(address), 5) is False
            async with asyncio.timeout(5):
                while len(closed) < checks:
                    await asyncio.sleep(0.01)
            assert len(opened) == checks

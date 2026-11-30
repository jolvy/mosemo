"""Move records between real Kafka topics and delete the moved source records."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from aiokafka import AIOKafkaConsumer
from aiokafka.admin import AIOKafkaAdminClient, RecordsToDelete
from aiokafka.errors import KafkaError
from faststream.kafka import KafkaBroker

from mosemo.platform.messaging import transfer as transfer_module
from mosemo.platform.messaging.publisher import KafkaPublisher
from mosemo.platform.messaging.transfer import (
    RecordTransferError,
    TransferResult,
    transfer_records,
)
from tests.support.kafka import KafkaResources, capture_records

RECORDS = (
    (b"account-a", b"first"),
    (b"account-b", b"second"),
    (None, b"third"),
)


@asynccontextmanager
async def producer(bootstrap_servers: str) -> AsyncIterator[KafkaBroker]:
    broker = KafkaBroker(bootstrap_servers, acks=1, logger=None)
    try:
        await broker.start()
        yield broker
    finally:
        await broker.stop()


async def keep(broker: KafkaBroker, topic: str, *, key: bytes | None, value: bytes):
    await broker.publish(
        value,
        topic=topic,
        key=key,
        headers={"skipped-error-code": "kept"},
        no_confirm=False,
    )


async def keep_records(resources: KafkaResources) -> None:
    async with producer(resources.config.bootstrap_servers) as broker:
        for key, value in RECORDS:
            await keep(broker, resources.config.skipped_topic, key=key, value=value)


async def skipped_offsets(resources: KafkaResources) -> tuple[int, int]:
    topic = resources.config.skipped_topic
    [start] = (await resources.admin.start_offsets(topic)).values()
    [end] = (await resources.admin.end_offsets(topic)).values()
    return start, end


async def transfer(
    resources: KafkaResources, *, target: str | None = None
) -> TransferResult:
    config = resources.config
    return await transfer_records(
        config.bootstrap_servers,
        source=config.skipped_topic,
        target=target or config.topic,
    )


@pytest.mark.asyncio
async def test_transfer_moves_keys_and_values_and_deletes_the_source_records(
    integration_kafka: KafkaResources,
):
    await keep_records(integration_kafka)

    assert await transfer(integration_kafka) == TransferResult(moved=3, unread=0)

    async with capture_records(integration_kafka.config) as records:
        async with asyncio.timeout(30):
            moved = [await records.get() for _ in RECORDS]
    assert sorted((r.key or b"", r.value) for r in moved) == sorted(
        (key or b"", value) for key, value in RECORDS
    )
    # FastStream adds its own headers; the source record headers stay behind.
    assert all("skipped-error-code" not in dict(record.headers) for record in moved)
    assert await skipped_offsets(integration_kafka) == (3, 3)


@pytest.mark.asyncio
async def test_transfer_right_after_a_transfer_moves_nothing(
    integration_kafka: KafkaResources,
):
    config = integration_kafka.config
    await keep_records(integration_kafka)
    assert await transfer(integration_kafka) == TransferResult(moved=3, unread=0)
    ends = await integration_kafka.admin.end_offsets(config.topic)

    assert await transfer(integration_kafka) == TransferResult(moved=0, unread=0)

    assert await integration_kafka.admin.end_offsets(config.topic) == ends
    assert sum(ends.values()) == 3


@pytest.mark.asyncio
async def test_failed_publication_keeps_the_source_records(
    integration_kafka: KafkaResources,
):
    await keep_records(integration_kafka)

    with pytest.raises(RecordTransferError) as error:
        await transfer(integration_kafka, target=f"test.missing.{uuid4().hex}")

    assert str(error.value) == "DeliveryUnavailableError"

    assert await skipped_offsets(integration_kafka) == (0, 3)


@pytest.mark.asyncio
async def test_failed_deletion_raises_a_transfer_error(
    integration_kafka: KafkaResources, monkeypatch: pytest.MonkeyPatch
):
    async def fail(self, records_to_delete, timeout_ms=None):
        raise KafkaError("injected deletion failure")

    await keep_records(integration_kafka)
    monkeypatch.setattr(AIOKafkaAdminClient, "delete_records", fail)

    with pytest.raises(RecordTransferError) as error:
        await transfer(integration_kafka)

    assert str(error.value) == "KafkaError"
    assert await skipped_offsets(integration_kafka) == (0, 3)


@pytest.mark.asyncio
async def test_records_kept_after_the_end_offset_was_read_stay_in_the_source(
    integration_kafka: KafkaResources, monkeypatch: pytest.MonkeyPatch
):
    config = integration_kafka.config
    publish = KafkaPublisher.publish
    late: list[bytes] = []

    async def publish_and_keep_one_more(self, **kwargs):
        if not late:
            late.append(b"late")
            async with producer(config.bootstrap_servers) as broker:
                await keep(
                    broker, config.skipped_topic, key=b"account-c", value=b"late"
                )
        await publish(self, **kwargs)

    await keep_records(integration_kafka)
    monkeypatch.setattr(KafkaPublisher, "publish", publish_and_keep_one_more)

    assert await transfer(integration_kafka) == TransferResult(moved=3, unread=0)

    assert await skipped_offsets(integration_kafka) == (3, 4)
    ends = await integration_kafka.admin.end_offsets(config.topic)
    assert sum(ends.values()) == 3


def expire_after_reading_end_offsets(
    resources: KafkaResources, monkeypatch: pytest.MonkeyPatch, *, kept: int
) -> None:
    """Delete all but the last `kept` records right after the end offsets are read."""
    end_offsets = AIOKafkaConsumer.end_offsets

    async def expire(self, partitions):
        ends = await end_offsets(self, partitions)
        admin = AIOKafkaAdminClient(
            bootstrap_servers=resources.config.bootstrap_servers
        )
        try:
            await admin.start()
            await admin.delete_records(
                {tp: RecordsToDelete(end - kept) for tp, end in ends.items()}
            )
        finally:
            await admin.close()
        return ends

    monkeypatch.setattr(AIOKafkaConsumer, "end_offsets", expire)


@pytest.mark.asyncio
async def test_reading_ends_when_the_rest_of_the_range_expires(
    integration_kafka: KafkaResources, monkeypatch: pytest.MonkeyPatch
):
    config = integration_kafka.config
    await keep_records(integration_kafka)
    # Retention removes every record after the range was read.
    expire_after_reading_end_offsets(integration_kafka, monkeypatch, kept=0)

    assert await transfer(integration_kafka) == TransferResult(moved=0, unread=3)

    assert await skipped_offsets(integration_kafka) == (3, 3)
    ends = await integration_kafka.admin.end_offsets(config.topic)
    assert sum(ends.values()) == 0


@pytest.mark.asyncio
async def test_records_gone_before_being_read_are_counted_as_unread(
    integration_kafka: KafkaResources, monkeypatch: pytest.MonkeyPatch
):
    config = integration_kafka.config
    await keep_records(integration_kafka)
    expire_after_reading_end_offsets(integration_kafka, monkeypatch, kept=1)

    assert await transfer(integration_kafka) == TransferResult(moved=1, unread=2)

    ends = await integration_kafka.admin.end_offsets(config.topic)
    assert sum(ends.values()) == 1
    assert await skipped_offsets(integration_kafka) == (3, 3)


@pytest.mark.asyncio
async def test_a_position_that_never_resolves_fails_and_keeps_the_source_records(
    integration_kafka: KafkaResources, monkeypatch: pytest.MonkeyPatch
):
    async def wait_forever(self, partition):
        await asyncio.Event().wait()

    await keep_records(integration_kafka)
    monkeypatch.setattr(AIOKafkaConsumer, "position", wait_forever)
    monkeypatch.setattr(transfer_module, "READ_TIMEOUT_MS", 100)

    with pytest.raises(RecordTransferError) as error:
        await transfer(integration_kafka)

    assert str(error.value) == "TimeoutError"
    assert await skipped_offsets(integration_kafka) == (0, 3)

"""Move every record of one topic to another topic, then delete the moved ones.

Only the records below the end offsets read at the start move; records that
arrive later stay in the source topic. No consumer group is used and no offset
is committed: the records left in the source topic are the ones not yet moved.

The source topic uses neither transactions nor compaction, so its offsets are
consecutive: the range read at the start holds end - start records, and the
ones not moved vanished (retention, another run's deletion) before being read.
"""

import asyncio
from dataclasses import dataclass

from aiokafka import AIOKafkaConsumer, TopicPartition
from aiokafka.admin import AIOKafkaAdminClient, RecordsToDelete
from aiokafka.errors import KafkaError, for_code

from mosemo.platform.messaging.publisher import DeliveryUnavailableError, KafkaPublisher
from mosemo.platform.messaging.runtime import kafka_publisher

# A fetch that returns nothing for this long while records remain below the
# end offset means the source cannot be read.
READ_TIMEOUT_MS = 10_000
REQUEST_TIMEOUT_MS = 10_000

type OffsetRanges = dict[TopicPartition, tuple[int, int]]


@dataclass(frozen=True)
class TransferResult:
    """Records acknowledged by the target and records gone before being read."""

    moved: int
    unread: int


class RecordTransferError(Exception):
    """Reading offsets or records, publishing or deleting failed.

    Safe diagnostic only; does not carry record contents.
    """


async def transfer_records(
    bootstrap_servers: str, *, source: str, target: str
) -> TransferResult:
    """Move the records of `source` to `target` and count moved and unread ones.

    Keys and values move unchanged; headers and partitions do not. The source
    records are deleted only after every publication was acknowledged.
    """
    try:
        return await _transfer(bootstrap_servers, source=source, target=target)
    except (
        KafkaError,
        DeliveryUnavailableError,
        ConnectionError,
        TimeoutError,
    ) as error:
        raise RecordTransferError(type(error).__name__) from error


async def _transfer(
    bootstrap_servers: str, *, source: str, target: str
) -> TransferResult:
    admin = AIOKafkaAdminClient(
        bootstrap_servers=bootstrap_servers, request_timeout_ms=REQUEST_TIMEOUT_MS
    )
    try:
        await admin.start()
        partitions = await _partitions(admin, source)
        ranges, moved = await _move(bootstrap_servers, partitions, target=target)
        if ranges:
            # Kafka deletes only everything before a position, never one record.
            await admin.delete_records(
                {tp: RecordsToDelete(end) for tp, (_start, end) in ranges.items()}
            )
    finally:
        await admin.close()
    in_range = sum(end - start for start, end in ranges.values())
    return TransferResult(moved=moved, unread=in_range - moved)


async def _partitions(admin: AIOKafkaAdminClient, topic: str) -> list[TopicPartition]:
    [description] = await admin.describe_topics([topic])
    if description["error_code"]:
        raise for_code(description["error_code"])("transfer source topic")
    return sorted(
        TopicPartition(topic, part["partition"]) for part in description["partitions"]
    )


async def _move(
    bootstrap_servers: str, partitions: list[TopicPartition], *, target: str
) -> tuple[OffsetRanges, int]:
    consumer = AIOKafkaConsumer(
        bootstrap_servers=bootstrap_servers,
        group_id=None,
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        request_timeout_ms=REQUEST_TIMEOUT_MS,
    )
    try:
        await consumer.start()
        starts = await consumer.beginning_offsets(partitions)
        ends = await consumer.end_offsets(partitions)
        ranges = {
            tp: (starts[tp], ends[tp]) for tp in partitions if starts[tp] < ends[tp]
        }
        if not ranges:
            return ranges, 0
        async with kafka_publisher(bootstrap_servers, topic=target) as publisher:
            return ranges, await _publish_ranges(consumer, ranges, publisher=publisher)
    finally:
        await consumer.stop()


async def _publish_ranges(
    consumer: AIOKafkaConsumer, ranges: OffsetRanges, *, publisher: KafkaPublisher
) -> int:
    consumer.assign(list(ranges))
    moved = 0
    for tp, (start, end) in ranges.items():
        consumer.seek(tp, start)
        # Records that expire while reading move the position to the new start.
        while await _position(consumer, tp) < end:
            fetched = await consumer.getmany(tp, timeout_ms=READ_TIMEOUT_MS)
            # When the rest of the range expired, the reset position reaches
            # the end offset with nothing left to fetch: the read is complete.
            if not fetched and await _position(consumer, tp) < end:
                raise TimeoutError("transfer source read")
            for record in fetched.get(tp, []):
                if record.offset >= end:
                    break
                await publisher.publish(key=record.key, value=record.value or b"")
                moved += 1
    return moved


async def _position(consumer: AIOKafkaConsumer, tp: TopicPartition) -> int:
    # aiokafka waits for a position reset without end while the broker is away.
    async with asyncio.timeout(READ_TIMEOUT_MS / 1000):
        return await consumer.position(tp)

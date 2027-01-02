"""Kafka client lifecycles for the separate API and Consumer processes."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from aiokafka.admin import AIOKafkaAdminClient
from aiokafka.errors import KafkaError
from faststream.kafka import KafkaBroker

from mosemo.platform.messaging.publisher import KafkaPublisher

# Each connection or request step closes its own silent connection after this.
_ANSWER_STEP_TIMEOUT_MS = 1000
# Bounds the whole check when several brokers do not answer.
_ANSWER_TIMEOUT_SECONDS = 3


async def kafka_answers(bootstrap_servers: str) -> bool:
    """Whether a broker answers a new connection right now.

    Every call connects anew and asks for versions and metadata, so nothing
    cached can hide an outage.
    """
    admin = AIOKafkaAdminClient(
        bootstrap_servers=bootstrap_servers,
        request_timeout_ms=_ANSWER_STEP_TIMEOUT_MS,
    )
    try:
        async with asyncio.timeout(_ANSWER_TIMEOUT_SECONDS):
            await admin.start()
    except KafkaError, TimeoutError:
        return False
    finally:
        await admin.close()
    return True


def consumer_broker(bootstrap_servers: str) -> KafkaBroker:
    # The Consumer's one broker also publishes skipped batches to their topic.
    return KafkaBroker(
        bootstrap_servers,
        logger=None,
        graceful_timeout=0,
        acks=1,
        compression_type="zstd",
    )


@asynccontextmanager
async def kafka_publisher(
    bootstrap_servers: str, *, topic: str
) -> AsyncIterator[KafkaPublisher]:
    broker = KafkaBroker(
        bootstrap_servers,
        logger=None,
        acks=1,
        compression_type="zstd",
    )
    try:
        await broker.start()
        yield KafkaPublisher(broker, topic=topic)
    finally:
        await broker.stop()

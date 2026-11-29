"""Kafka client lifecycles for the separate API and Consumer processes."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from faststream.kafka import KafkaBroker

from mosemo.platform.messaging.publisher import KafkaPublisher


def consumer_broker(bootstrap_servers: str) -> KafkaBroker:
    # The Consumer's one broker also publishes skipped batches to their topic.
    return KafkaBroker(
        bootstrap_servers,
        logger=None,
        graceful_timeout=0,
        acks=1,
    )


@asynccontextmanager
async def kafka_publisher(
    bootstrap_servers: str, *, topic: str
) -> AsyncIterator[KafkaPublisher]:
    broker = KafkaBroker(
        bootstrap_servers,
        logger=None,
        acks=1,
    )
    try:
        await broker.start()
        yield KafkaPublisher(broker, topic=topic)
    finally:
        await broker.stop()

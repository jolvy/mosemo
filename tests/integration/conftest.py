from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
import pytest_asyncio
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from mosemo.platform.messaging.config import BatchDeliveryConfig
from mosemo.platform.redis.client import create_redis_client
from tests.support.containers import kafka_broker, migrated_database, redis_server
from tests.support.kafka import KafkaResources, KafkaTestAdmin


@pytest.fixture(scope="session")
def integration_kafka_broker():
    with kafka_broker() as broker:
        yield broker


@pytest_asyncio.fixture
async def integration_kafka(integration_kafka_broker) -> AsyncIterator[KafkaResources]:
    broker = integration_kafka_broker
    suffix = uuid4().hex
    config = BatchDeliveryConfig(
        bootstrap_servers=broker.get_bootstrap_server(),
        topic=f"test.activities.{suffix}",
        skipped_topic=f"test.activities.{suffix}.skipped",
        group_id=f"test.activity-batches.{suffix}",
    )
    async with KafkaTestAdmin(config.bootstrap_servers) as admin:
        try:
            assert await admin.prepare_topic(config.topic) == 2
            assert await admin.prepare_topic(config.skipped_topic, 1) == 1
            yield KafkaResources(config=config, admin=admin)
        finally:
            try:
                await admin.delete_group(config.group_id)
            finally:
                try:
                    await admin.delete_topic(config.topic)
                finally:
                    await admin.delete_topic(config.skipped_topic)


@pytest.fixture(scope="session")
def integration_database_url():
    with migrated_database() as database_url:
        yield database_url


@pytest_asyncio.fixture
async def integration_session(
    integration_database_url: str,
) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(integration_database_url)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            session = AsyncSession(
                bind=connection,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            try:
                yield session
            finally:
                await session.close()
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        await engine.dispose()


@pytest.fixture(scope="session")
def integration_redis_url():
    with redis_server() as redis_url:
        yield redis_url


@pytest_asyncio.fixture
async def integration_redis(integration_redis_url: str) -> AsyncIterator[Redis]:
    """A client of an emptied Redis, so tests do not see each other's keys."""
    client = create_redis_client(integration_redis_url)
    try:
        await client.flushdb()
        yield client
    finally:
        await client.aclose()

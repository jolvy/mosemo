"""Docker PostgreSQL, Kafka and Redis that the integration and E2E fixtures start."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from testcontainers.community.kafka import KafkaContainer
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from tests.support.kafka import KAFKA_IMAGE

ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def kafka_broker() -> Iterator[KafkaContainer]:
    """A KRaft broker without topic auto-creation, as Compose runs it."""
    script = ROOT / "scripts/init-kafka-topic.sh"
    with (
        KafkaContainer(KAFKA_IMAGE)
        .with_kraft()
        .with_env("KAFKA_AUTO_CREATE_TOPICS_ENABLE", "false")
        .with_volume_mapping(str(script), "/init-kafka-topic.sh", mode="ro") as broker
    ):
        yield broker


@contextmanager
def migrated_database() -> Iterator[str]:
    """The asyncpg URL of a PostgreSQL migrated to the Alembic head."""
    with PostgresContainer("pgvector/pgvector:pg18", driver="asyncpg") as postgres:
        database_url = postgres.get_connection_url()

        config = Config("alembic.ini")
        config.set_main_option(
            "sqlalchemy.url",
            database_url,
        )
        command.upgrade(config, "head")

        yield database_url


@contextmanager
def redis_server() -> Iterator[str]:
    """The URL of a Redis that refuses writes when full, as Compose runs it."""
    with RedisContainer("redis:7.0-alpine").with_command(
        "redis-server --maxmemory-policy noeviction"
    ) as redis:
        host = redis.get_container_host_ip()
        port = redis.get_exposed_port(redis.port)
        yield f"redis://{host}:{port}/0"

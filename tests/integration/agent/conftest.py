from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from tests.support.analytics_batch import BatchWorld, create_database


@pytest.fixture(scope="session")
def agent_lookup_database_url(integration_database_url: str) -> str:
    """A database of the activity lookup tests alone, emptied after each test."""
    return create_database(integration_database_url, "agent_lookup")


@pytest_asyncio.fixture
async def world(agent_lookup_database_url: str, tmp_path) -> AsyncIterator[BatchWorld]:
    world = BatchWorld(agent_lookup_database_url, tmp_path)
    try:
        yield world
    finally:
        await world.close()
        await world.reset()

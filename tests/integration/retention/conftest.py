from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests.support.analytics_batch import create_database


@pytest.fixture(scope="session")
def purge_database_url(integration_database_url: str) -> str:
    """A database of the purge tests alone: the job takes every deleted account."""
    return create_database(integration_database_url, "retention_purge")


@pytest_asyncio.fixture
async def factory(
    purge_database_url: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(purge_database_url)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("TRUNCATE accounts, account_purges CASCADE"))
        await engine.dispose()

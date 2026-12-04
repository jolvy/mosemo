import logging
from collections.abc import AsyncIterator, Iterator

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


@pytest.fixture
def mosemo_logs(
    caplog: pytest.LogCaptureFixture,
) -> Iterator[pytest.LogCaptureFixture]:
    """Every `mosemo` record at any level, delivered to caplog alone.

    Alembic's fileConfig in the migration fixture disables existing loggers,
    and logging configuration decides where `mosemo` records propagate.
    """
    root = logging.getLogger("mosemo")
    children = [
        logger
        for name, logger in logging.root.manager.loggerDict.items()
        if name.startswith("mosemo.") and isinstance(logger, logging.Logger)
    ]
    saved = [(logger, logger.disabled) for logger in [root, *children]]
    saved_root = (root.propagate, root.level)
    for logger in [root, *children]:
        logger.disabled = False
    root.propagate = False
    root.setLevel(logging.DEBUG)
    root.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.DEBUG)
    try:
        yield caplog
    finally:
        root.removeHandler(caplog.handler)
        root.propagate, level = saved_root
        root.setLevel(level)
        for logger, disabled in saved:
            logger.disabled = disabled

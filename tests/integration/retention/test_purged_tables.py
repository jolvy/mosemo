"""Every table that reaches `accounts` is purged (#400 TC-6).

The catalog of the head schema decides which tables hold an account's rows:
`accounts` and every table with a foreign key to one of them, transitively.
The purge job's tables are the ones its steps and finishing transaction delete
from, plus the ones declared to go with them by CASCADE.
"""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from mosemo.retention.domain.purges import PurgeStep
from tests.support.retention import PURGED_TABLES, TABLE_OF_STEP

REACHING_ACCOUNTS = text("""
WITH RECURSIVE reaching(name) AS (
    SELECT 'accounts'::name
    UNION
    SELECT child.relname
    FROM pg_constraint AS fk
    JOIN pg_class AS child ON child.oid = fk.conrelid
    JOIN pg_class AS parent ON parent.oid = fk.confrelid
    JOIN reaching ON reaching.name = parent.relname
    WHERE fk.contype = 'f'
      AND child.relnamespace = 'public'::regnamespace
)
SELECT name FROM reaching
""")


async def tables_reaching_accounts(database_url: str) -> set[str]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return set((await connection.execute(REACHING_ACCOUNTS)).scalars())
    finally:
        await engine.dispose()


def test_every_step_names_its_table() -> None:
    assert list(TABLE_OF_STEP) == list(PurgeStep)


def test_purged_tables_are_the_tables_that_reach_accounts(
    integration_database_url: str,
) -> None:
    reaching = asyncio.run(tables_reaching_accounts(integration_database_url))

    assert reaching == set(PURGED_TABLES)
    assert len(PURGED_TABLES) == len(set(PURGED_TABLES))

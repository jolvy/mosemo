from uuid import UUID

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.retention.domain.purges import AccountPurge
from mosemo.retention.infrastructure.tables import account_purges


class AccountPurgeRepository:
    async def add_if_absent(
        self, db_session: AsyncSession, purge: AccountPurge
    ) -> None:
        """Insert the purge unless the account already has one; an earlier
        run's row keeps its `started_at`."""
        await db_session.execute(
            insert(account_purges)
            .values(
                account_id=purge.account_id,
                requested_at=purge.requested_at,
                started_at=purge.started_at,
            )
            .on_conflict_do_nothing(index_elements=[account_purges.c.account_id])
        )

    async def find(
        self, db_session: AsyncSession, account_id: UUID
    ) -> AccountPurge | None:
        return await db_session.get(AccountPurge, account_id, populate_existing=True)

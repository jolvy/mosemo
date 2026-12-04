from uuid import UUID

from sqlalchemy import Table, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.infrastructure.tables import (
    agent_answer_records,
    agent_conversations,
    agent_questions,
)


class AgentRowDeleter:
    """Deletes an account's agent rows straight from the tables, one batch of
    one table per call, without loading any conversation."""

    async def delete_answer_records(
        self, db_session: AsyncSession, account_id: UUID, *, limit: int
    ) -> int:
        return await _delete_account_rows(
            db_session, agent_answer_records, account_id=account_id, limit=limit
        )

    async def delete_questions(
        self, db_session: AsyncSession, account_id: UUID, *, limit: int
    ) -> int:
        return await _delete_account_rows(
            db_session, agent_questions, account_id=account_id, limit=limit
        )

    async def delete_conversations(
        self, db_session: AsyncSession, account_id: UUID, *, limit: int
    ) -> int:
        return await _delete_account_rows(
            db_session, agent_conversations, account_id=account_id, limit=limit
        )


async def _delete_account_rows(
    db_session: AsyncSession, table: Table, *, account_id: UUID, limit: int
) -> int:
    """Delete up to `limit` of the account's rows of `table` in `id` order;
    return how many were deleted."""
    chosen = (
        select(table.c.id)
        .where(table.c.account_id == account_id)
        .order_by(table.c.id)
        .limit(limit)
    )
    deleted = await db_session.scalars(
        delete(table)
        .where(table.c.account_id == account_id, table.c.id.in_(chosen))
        .returning(table.c.id)
    )
    return len(deleted.all())

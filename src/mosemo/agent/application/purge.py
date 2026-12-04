from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.agent.infrastructure.purges import AgentRowDeleter


class AgentPurger:
    """Deletes a deleted account's agent rows one batch of one table at a time
    inside the caller's transaction; the caller decides the order and repeats
    each method until it returns 0."""

    def __init__(self, *, rows: AgentRowDeleter) -> None:
        self._rows = rows

    async def purge_answer_records(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` answer records; return how many."""
        return await self._rows.delete_answer_records(
            db_session, account_id, limit=batch_size
        )

    async def purge_questions(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` questions; return how many."""
        return await self._rows.delete_questions(
            db_session, account_id, limit=batch_size
        )

    async def purge_conversations(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` conversations; return how many."""
        return await self._rows.delete_conversations(
            db_session, account_id, limit=batch_size
        )

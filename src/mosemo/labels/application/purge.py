from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.labels.infrastructure.labels import LabelRepository


class LabelPurger:
    """Deletes a deleted account's labels one batch at a time inside the
    caller's transaction; the caller decides the order and repeats until 0."""

    def __init__(self, *, labels: LabelRepository) -> None:
        self._labels = labels

    async def purge_labels(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` labels; return how many, 0 when none are left."""
        return await self._labels.delete_account_rows(
            db_session, account_id, limit=batch_size
        )

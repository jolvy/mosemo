"""Batch receipt persistence within the caller's processing transaction."""

from uuid import UUID

from sqlalchemy import delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.observation.domain.activities import ActivityBatchReceipt
from mosemo.observation.infrastructure.tables import activity_batch_receipts


class BatchReceiptRepository:
    async def has_for_account(self, db_session: AsyncSession, account_id: UUID) -> bool:
        return (
            await db_session.scalar(
                select(activity_batch_receipts.c.batch_id)
                .where(activity_batch_receipts.c.account_id == account_id)
                .limit(1)
            )
        ) is not None

    async def claim(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        device_id: UUID,
        batch_id: UUID,
        fingerprint: str,
    ) -> ActivityBatchReceipt | None:
        return await db_session.scalar(
            insert(ActivityBatchReceipt)
            .values(
                account_id=account_id,
                device_id=device_id,
                batch_id=batch_id,
                fingerprint=fingerprint,
                results=[],
            )
            .on_conflict_do_nothing()
            .returning(ActivityBatchReceipt)
        )

    async def find(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        device_id: UUID,
        batch_id: UUID,
    ) -> ActivityBatchReceipt | None:
        return await db_session.get(
            ActivityBatchReceipt, (account_id, device_id, batch_id)
        )

    async def delete_account_rows(
        self, db_session: AsyncSession, account_id: UUID, *, limit: int
    ) -> int:
        """Delete up to `limit` of the account's receipts in primary key order;
        return how many were deleted."""
        receipts = activity_batch_receipts
        chosen = (
            select(receipts.c.device_id, receipts.c.batch_id)
            .where(receipts.c.account_id == account_id)
            .order_by(receipts.c.device_id, receipts.c.batch_id)
            .limit(limit)
        )
        deleted = await db_session.scalars(
            delete(receipts)
            .where(
                receipts.c.account_id == account_id,
                tuple_(receipts.c.device_id, receipts.c.batch_id).in_(chosen),
            )
            .returning(receipts.c.batch_id)
        )
        return len(deleted.all())

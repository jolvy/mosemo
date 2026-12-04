from collections.abc import Collection
from uuid import UUID

from sqlalchemy import ColumnElement, delete, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.labeling.domain.confirmations import ActivityLabelConfirmation
from mosemo.labeling.infrastructure.tables import activity_label_confirmations


class ConfirmationRepository:
    def add(
        self, db_session: AsyncSession, confirmation: ActivityLabelConfirmation
    ) -> None:
        db_session.add(confirmation)

    async def find(
        self, db_session: AsyncSession, *, account_id: UUID, first_event_id: UUID
    ) -> ActivityLabelConfirmation | None:
        return await db_session.scalar(
            select(ActivityLabelConfirmation).where(
                activity_label_confirmations.c.account_id == account_id,
                activity_label_confirmations.c.first_event_id == first_event_id,
            )
        )

    async def list_by_first_events(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        first_event_ids: Collection[UUID],
    ) -> list[ActivityLabelConfirmation]:
        if not first_event_ids:
            return []
        result = await db_session.scalars(
            select(ActivityLabelConfirmation).where(
                activity_label_confirmations.c.account_id == account_id,
                activity_label_confirmations.c.first_event_id.in_(first_event_ids),
            )
        )
        return list(result.all())

    async def list_latest(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        exclude_first_event_id: UUID,
        limit: int,
    ) -> list[ActivityLabelConfirmation]:
        """The account's latest `limit` confirmations, most recently updated first."""
        return await self._list_latest(
            db_session,
            account_id=account_id,
            exclude_first_event_id=exclude_first_event_id,
            limit=limit,
        )

    async def list_latest_same_activity(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        exclude_first_event_id: UUID,
        activity: str,
        limit: int,
    ) -> list[ActivityLabelConfirmation]:
        """Like `list_latest`, only confirmations recorded with `activity`."""
        return await self._list_latest(
            db_session,
            activity_label_confirmations.c.activity == activity,
            account_id=account_id,
            exclude_first_event_id=exclude_first_event_id,
            limit=limit,
        )

    async def list_latest_same_place(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        exclude_first_event_id: UUID,
        place: str,
        limit: int,
    ) -> list[ActivityLabelConfirmation]:
        """Like `list_latest`, only confirmations recorded with `place`."""
        return await self._list_latest(
            db_session,
            activity_label_confirmations.c.place == place,
            account_id=account_id,
            exclude_first_event_id=exclude_first_event_id,
            limit=limit,
        )

    @staticmethod
    async def _list_latest(
        db_session: AsyncSession,
        *conditions: ColumnElement[bool],
        account_id: UUID,
        exclude_first_event_id: UUID,
        limit: int,
    ) -> list[ActivityLabelConfirmation]:
        result = await db_session.scalars(
            select(ActivityLabelConfirmation)
            .where(
                activity_label_confirmations.c.account_id == account_id,
                activity_label_confirmations.c.first_event_id != exclude_first_event_id,
                *conditions,
            )
            .order_by(
                activity_label_confirmations.c.updated_at.desc(),
                activity_label_confirmations.c.id.desc(),
            )
            .limit(limit)
        )
        return list(result.all())

    async def list_by_keys(
        self, db_session: AsyncSession, keys: list[tuple[UUID, UUID]]
    ) -> list[ActivityLabelConfirmation]:
        """Confirmations by `(account_id, first_event_id)` across accounts."""
        result = await db_session.scalars(
            select(ActivityLabelConfirmation).where(
                tuple_(
                    activity_label_confirmations.c.account_id,
                    activity_label_confirmations.c.first_event_id,
                ).in_(keys)
            )
        )
        return list(result.all())

    async def delete_account_rows(
        self, db_session: AsyncSession, account_id: UUID, *, limit: int
    ) -> int:
        """Delete up to `limit` of the account's confirmations in primary key
        order; return how many were deleted."""
        confirmations = activity_label_confirmations
        chosen = (
            select(confirmations.c.id)
            .where(confirmations.c.account_id == account_id)
            .order_by(confirmations.c.id)
            .limit(limit)
        )
        deleted = await db_session.scalars(
            delete(confirmations)
            .where(confirmations.c.id.in_(chosen))
            .returning(confirmations.c.id)
        )
        return len(deleted.all())

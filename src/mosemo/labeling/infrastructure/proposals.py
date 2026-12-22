from uuid import UUID

from sqlalchemy import delete, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.labeling.domain.proposals import ActivityLabelProposal
from mosemo.labeling.infrastructure.tables import activity_label_proposals


class ProposalRepository:
    def add(self, db_session: AsyncSession, proposal: ActivityLabelProposal) -> None:
        db_session.add(proposal)

    async def find_by_id(
        self, db_session: AsyncSession, proposal_id: UUID
    ) -> ActivityLabelProposal | None:
        return await db_session.get(ActivityLabelProposal, proposal_id)

    async def find_by_id_for_update(
        self, db_session: AsyncSession, proposal_id: UUID
    ) -> ActivityLabelProposal | None:
        return await db_session.scalar(
            select(ActivityLabelProposal)
            .where(activity_label_proposals.c.id == proposal_id)
            .with_for_update()
        )

    async def find(
        self,
        db_session: AsyncSession,
        *,
        account_id: UUID,
        first_event_id: UUID,
        segment_version: str,
    ) -> ActivityLabelProposal | None:
        return await db_session.scalar(
            select(ActivityLabelProposal).where(
                activity_label_proposals.c.account_id == account_id,
                activity_label_proposals.c.first_event_id == first_event_id,
                activity_label_proposals.c.segment_version == segment_version,
            )
        )

    async def list_by_keys(
        self, db_session: AsyncSession, keys: list[tuple[UUID, UUID, str]]
    ) -> list[ActivityLabelProposal]:
        """Proposals by `(account_id, first_event_id, segment_version)`."""
        result = await db_session.scalars(
            select(ActivityLabelProposal).where(
                tuple_(
                    activity_label_proposals.c.account_id,
                    activity_label_proposals.c.first_event_id,
                    activity_label_proposals.c.segment_version,
                ).in_(keys)
            )
        )
        return list(result.all())

    async def delete_account_rows(
        self, db_session: AsyncSession, account_id: UUID, *, limit: int
    ) -> int:
        """Delete up to `limit` of the account's proposals in primary key order;
        return how many were deleted."""
        proposals = activity_label_proposals
        chosen = (
            select(proposals.c.id)
            .where(proposals.c.account_id == account_id)
            .order_by(proposals.c.id)
            .limit(limit)
        )
        deleted = await db_session.scalars(
            delete(proposals)
            .where(proposals.c.id.in_(chosen))
            .returning(proposals.c.id)
        )
        return len(deleted.all())

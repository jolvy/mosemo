from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.labeling.domain.proposals import (
    ActivityLabelProposalStatus,
    SuggestionStrength,
)
from mosemo.labeling.domain.thresholds import ReviewedSuggestion, SuggestionThreshold
from mosemo.labeling.infrastructure.tables import (
    activity_label_confirmations,
    activity_label_proposals,
    label_suggestion_thresholds,
)


class ThresholdRepository:
    async def get_or_create(
        self, db_session: AsyncSession, threshold: SuggestionThreshold
    ) -> SuggestionThreshold:
        """Insert `threshold` unless the account already has one; return the
        account's threshold."""
        created = await db_session.scalar(
            insert(SuggestionThreshold)
            .values(
                account_id=threshold.account_id,
                value=threshold.value,
                evaluated_at=threshold.evaluated_at,
            )
            .on_conflict_do_nothing(
                index_elements=[label_suggestion_thresholds.c.account_id]
            )
            .returning(SuggestionThreshold)
        )
        if created is not None:
            return created
        existing = await db_session.get(
            SuggestionThreshold, threshold.account_id, populate_existing=True
        )
        if existing is None:
            raise RuntimeError("threshold conflict could not be resolved")
        return existing

    async def delete_account_rows(
        self, db_session: AsyncSession, account_id: UUID, *, limit: int
    ) -> int:
        """Delete up to `limit` of the account's threshold rows (there is at
        most one); return how many were deleted."""
        thresholds = label_suggestion_thresholds
        chosen = (
            select(thresholds.c.account_id)
            .where(thresholds.c.account_id == account_id)
            .limit(limit)
        )
        deleted = await db_session.scalars(
            delete(thresholds)
            .where(thresholds.c.account_id.in_(chosen))
            .returning(thresholds.c.account_id)
        )
        return len(deleted.all())


class ReviewedSuggestionQuery:
    """The account's confirmed strong suggestions that recorded a threshold."""

    async def list_latest(
        self, db_session: AsyncSession, account_id: UUID, *, limit: int
    ) -> list[ReviewedSuggestion]:
        """Strong proposals with a recorded threshold whose segment version has
        a confirmation, by the confirmation's `updated_at`, latest first. A
        proposal is correct when the confirmation chose its label."""
        proposals = activity_label_proposals
        confirmations = activity_label_confirmations
        rows = await db_session.execute(
            select(
                confirmations.c.label_id.is_not_distinct_from(
                    proposals.c.suggested_label_id
                ),
                confirmations.c.updated_at,
            )
            .select_from(proposals)
            .join(
                confirmations,
                (confirmations.c.account_id == proposals.c.account_id)
                & (confirmations.c.first_event_id == proposals.c.first_event_id)
                & (confirmations.c.segment_version == proposals.c.segment_version),
            )
            .where(
                proposals.c.account_id == account_id,
                proposals.c.status == ActivityLabelProposalStatus.READY,
                proposals.c.strength == SuggestionStrength.STRONG,
                proposals.c.threshold.is_not(None),
            )
            .order_by(confirmations.c.updated_at.desc(), confirmations.c.id.desc())
            .limit(limit)
        )
        return [
            ReviewedSuggestion(correct=correct, reviewed_at=reviewed_at)
            for correct, reviewed_at in rows.all()
        ]

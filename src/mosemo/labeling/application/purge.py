from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.labeling.infrastructure.confirmations import ConfirmationRepository
from mosemo.labeling.infrastructure.embeddings import ActivityEmbeddingStore
from mosemo.labeling.infrastructure.proposals import ProposalRepository
from mosemo.labeling.infrastructure.thresholds import ThresholdRepository


class LabelingPurger:
    """Deletes a deleted account's labeling rows one batch of one table at a
    time inside the caller's transaction; the caller decides the order and
    repeats each method until it returns 0."""

    def __init__(
        self,
        *,
        confirmations: ConfirmationRepository,
        proposals: ProposalRepository,
        thresholds: ThresholdRepository,
        embeddings: ActivityEmbeddingStore,
    ) -> None:
        self._confirmations = confirmations
        self._proposals = proposals
        self._thresholds = thresholds
        self._embeddings = embeddings

    async def purge_label_confirmations(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` label confirmations; return how many."""
        return await self._confirmations.delete_account_rows(
            db_session, account_id, limit=batch_size
        )

    async def purge_label_proposals(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` label proposals; return how many."""
        return await self._proposals.delete_account_rows(
            db_session, account_id, limit=batch_size
        )

    async def purge_label_suggestion_thresholds(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete the account's suggestion threshold; return how many rows."""
        return await self._thresholds.delete_account_rows(
            db_session, account_id, limit=batch_size
        )

    async def purge_label_activity_embeddings(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` activity embeddings; return how many."""
        return await self._embeddings.delete_account_rows(
            db_session, account_id, limit=batch_size
        )

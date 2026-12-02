from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.analytics.infrastructure.daily_stats import DailyStatsRepository
from mosemo.analytics.infrastructure.markers import RecomputeMarkerRepository


class AnalyticsPurger:
    """Deletes a deleted account's analytics rows one batch of one table at a
    time inside the caller's transaction; the caller decides the order and
    repeats each method until it returns 0."""

    def __init__(
        self,
        *,
        daily_stats: DailyStatsRepository,
        markers: RecomputeMarkerRepository,
    ) -> None:
        self._daily_stats = daily_stats
        self._markers = markers

    async def purge_daily_stats(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` daily stats rows; return how many."""
        return await self._daily_stats.delete_account_rows(
            db_session, account_id, limit=batch_size
        )

    async def purge_daily_markers(
        self, db_session: AsyncSession, account_id: UUID, *, batch_size: int
    ) -> int:
        """Delete up to `batch_size` recompute markers; return how many."""
        return await self._markers.delete_account_rows(
            db_session, account_id, limit=batch_size
        )

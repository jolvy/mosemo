"""The deleted account purge (ADR 0017).

Each deleted account, oldest `deleted_at` first: one transaction records the
purge and reads the account's device IDs; each table's deletion then runs one
batch per transaction until it deletes nothing; a last transaction deletes the
identity rows and records `finished_at`. No account lock is held between the
transactions and no per-table progress is stored, so a run that stops midway
is redone from the first table by the next run.
"""

import logging
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from mosemo.analytics.public import AnalyticsPurger
from mosemo.identity.public import AccountDirectory, DeletedAccount, DeviceDirectory
from mosemo.labeling.public import LabelingPurger
from mosemo.labels.public import LabelPurger
from mosemo.observation.public import ObservationPurger
from mosemo.platform.database.transactions import (
    read_snapshot,
    reset_session,
    unit_of_work,
)
from mosemo.retention.domain.purges import AccountPurge, PurgeStep
from mosemo.retention.infrastructure.purges import AccountPurgeRepository
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher
from mosemo.shared.application.use_case import UseCase

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PurgeTarget:
    """The account whose rows are deleted and its device IDs (activity records
    have no account column)."""

    account_id: UUID
    device_ids: tuple[UUID, ...]


class AccountDataEraser:
    """Deletes one batch of one table of an account's rows through the other
    contexts' purgers, in the caller's transaction."""

    def __init__(
        self,
        *,
        devices: DeviceDirectory,
        observation: ObservationPurger,
        labeling: LabelingPurger,
        analytics: AnalyticsPurger,
        labels: LabelPurger,
    ) -> None:
        self._devices = devices
        self._observation = observation
        self._labeling = labeling
        self._analytics = analytics
        self._labels = labels

    async def target(self, db_session: AsyncSession, account_id: UUID) -> PurgeTarget:
        device_ids = await self._devices.list_device_ids(db_session, account_id)
        return PurgeTarget(account_id=account_id, device_ids=tuple(device_ids))

    async def delete_batch(
        self,
        db_session: AsyncSession,
        target: PurgeTarget,
        *,
        step: PurgeStep,
        batch_size: int,
    ) -> int:
        """Delete up to `batch_size` rows of `step`'s table; return how many,
        0 when none are left."""
        account_id = target.account_id
        match step:
            case PurgeStep.TIMELINE_SEGMENTS:
                purge = self._observation.purge_timeline_segments
            case PurgeStep.LABEL_CONFIRMATIONS:
                purge = self._labeling.purge_label_confirmations
            case PurgeStep.LABEL_PROPOSALS:
                purge = self._labeling.purge_label_proposals
            case PurgeStep.ACTIVITY_RECORDS:
                return await self._observation.purge_activity_records(
                    db_session, target.device_ids, batch_size=batch_size
                )
            case PurgeStep.FOCUS_SESSIONS:
                purge = self._observation.purge_focus_sessions
            case PurgeStep.BATCH_RECEIPTS:
                purge = self._observation.purge_batch_receipts
            case PurgeStep.DAILY_STATS:
                purge = self._analytics.purge_daily_stats
            case PurgeStep.DAILY_MARKERS:
                purge = self._analytics.purge_daily_markers
            case PurgeStep.LABELS:
                purge = self._labels.purge_labels
        return await purge(db_session, account_id, batch_size=batch_size)


@dataclass(kw_only=True)
class PurgeReport:
    """The run counters for the one log line (no account IDs)."""

    accounts: int = 0
    purged: int = 0
    failed_accounts: int = 0

    @property
    def failed(self) -> bool:
        """An account that raised waits for the next run and fails this one."""
        return self.failed_accounts > 0

    def fields(self) -> dict[str, object]:
        return {
            "accounts": self.accounts,
            "purged": self.purged,
            "failed": self.failed_accounts,
        }


class PurgeDeletedAccounts(UseCase):
    """Delete every deleted account's data, oldest deletion first.

    An account that raises is left for the next run and the others go on. The
    job never changes an account's state; it only deletes rows.
    """

    def __init__(
        self,
        *,
        accounts: AccountDirectory,
        eraser: AccountDataEraser,
        purges: AccountPurgeRepository,
        dispatcher: EventDispatcher,
        clock: Clock,
    ) -> None:
        self._accounts = accounts
        self._eraser = eraser
        self._purges = purges
        self._dispatcher = dispatcher
        self._clock = clock

    async def execute(
        self, db_session: AsyncSession, *, batch_size: int
    ) -> PurgeReport:
        async with read_snapshot(db_session):
            deleted = await self._accounts.list_deleted_accounts(db_session)
        report = PurgeReport(accounts=len(deleted))
        for account in deleted:
            try:
                await self._purge(db_session, account, batch_size=batch_size)
            except Exception:
                # The formatter keeps only the exception type and location.
                logger.exception(
                    "account purge failed", extra={"operation": "account_purge"}
                )
                report.failed_accounts += 1
            else:
                report.purged += 1
        return report

    async def _purge(
        self, db_session: AsyncSession, account: DeletedAccount, *, batch_size: int
    ) -> None:
        # Forget the objects an earlier account's transactions loaded.
        reset_session(db_session)
        account_id = account.account_id
        async with unit_of_work(db_session, self._dispatcher):
            await self._purges.add_if_absent(
                db_session,
                AccountPurge(
                    account_id=account_id,
                    requested_at=account.deleted_at,
                    started_at=self._clock(),
                ),
            )
            target = await self._eraser.target(db_session, account_id)
        for step in PurgeStep:
            while await self._delete_batch(
                db_session, target, step=step, batch_size=batch_size
            ):
                pass
        async with unit_of_work(db_session, self._dispatcher):
            await self._accounts.purge_account(db_session, account_id)
            purge = await self._purges.find(db_session, account_id)
            if purge is None:
                raise RuntimeError("the account purge row is missing")
            purge.finish(self._clock())

    async def _delete_batch(
        self,
        db_session: AsyncSession,
        target: PurgeTarget,
        *,
        step: PurgeStep,
        batch_size: int,
    ) -> int:
        async with unit_of_work(db_session, self._dispatcher):
            return await self._eraser.delete_batch(
                db_session, target, step=step, batch_size=batch_size
            )

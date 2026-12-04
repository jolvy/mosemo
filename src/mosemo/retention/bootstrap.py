"""Retention assembly for the assembly roots: mapping and the purge job."""

from datetime import time

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mosemo.agent.public import AgentPurger
from mosemo.analytics.public import AnalyticsPurger
from mosemo.identity.public import AccountDirectory
from mosemo.labeling.public import LabelingPurger
from mosemo.labels.public import LabelPurger
from mosemo.observation.public import ObservationPurger
from mosemo.platform.scheduling import BatchJob, JobReport, daily_at
from mosemo.retention.application.purge import (
    AccountDataEraser,
    PurgeDeletedAccounts,
)
from mosemo.retention.infrastructure.purges import AccountPurgeRepository
from mosemo.retention.infrastructure.tables import map_tables
from mosemo.shared.application.clock import Clock
from mosemo.shared.application.events import EventDispatcher

__all__ = [
    "ACCOUNT_PURGE_JOB_NAME",
    "AccountDataEraser",
    "create_account_data_eraser",
    "create_account_purge_job",
    "map_tables",
]

ACCOUNT_PURGE_JOB_NAME = "retention-account-purge"
# Rows one deletion transaction removes from one table.
PURGE_BATCH_SIZE = 1000
# 04:00 KST.
ACCOUNT_PURGE_TIME = time(19, 0)


def create_account_data_eraser(
    *,
    observation: ObservationPurger,
    labeling: LabelingPurger,
    agent: AgentPurger,
    analytics: AnalyticsPurger,
    labels: LabelPurger,
) -> AccountDataEraser:
    """The other contexts' collaborators come from the assembly root (other
    contexts' bootstraps are not imported here)."""
    return AccountDataEraser(
        observation=observation,
        labeling=labeling,
        agent=agent,
        analytics=analytics,
        labels=labels,
    )


def create_account_purge_job(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    accounts: AccountDirectory,
    eraser: AccountDataEraser,
    dispatcher: EventDispatcher,
    clock: Clock,
) -> BatchJob:
    """The deleted account purge: daily at 04:00 KST and once on start."""
    purge = PurgeDeletedAccounts(
        accounts=accounts,
        eraser=eraser,
        purges=AccountPurgeRepository(),
        dispatcher=dispatcher,
        clock=clock,
    )

    async def run() -> JobReport:
        async with session_factory() as db_session:
            report = await purge.execute(db_session, batch_size=PURGE_BATCH_SIZE)
        return JobReport(fields=report.fields(), failed=report.failed)

    return BatchJob(
        ACCOUNT_PURGE_JOB_NAME, run, daily_at(ACCOUNT_PURGE_TIME, run_on_start=True)
    )

"""Every batch job is registered here; add a job with one line in build_jobs."""

from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mosemo.agent import bootstrap as agent_bootstrap
from mosemo.analytics import bootstrap as analytics_bootstrap
from mosemo.analytics.bootstrap import AnalyticsBatchConfig
from mosemo.identity import bootstrap as identity_bootstrap
from mosemo.labeling import bootstrap as labeling_bootstrap
from mosemo.labeling.bootstrap import LabelProvider
from mosemo.labels import bootstrap as labels_bootstrap
from mosemo.observation import bootstrap as observation_bootstrap
from mosemo.platform.clock import utc_now
from mosemo.platform.providers import get_event_dispatcher
from mosemo.platform.scheduling import BatchJob
from mosemo.retention import bootstrap as retention_bootstrap
from mosemo.shared.application.events import EventDispatcher


def ensure_unique_names(jobs: Sequence[BatchJob]) -> None:
    names = [job.name for job in jobs]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"Duplicate batch job names: {', '.join(duplicates)}")


def register_analytics_handlers(dispatcher: EventDispatcher) -> None:
    """Subscribe analytics with collaborators built for this process."""
    analytics_bootstrap.register_handlers(
        dispatcher,
        timeline=observation_bootstrap.create_observation_timeline(),
        accounts=identity_bootstrap.create_account_directory(),
        focus_sessions=observation_bootstrap.create_focus_session_log(),
        clock=utc_now,
    )


def build_jobs(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    typesafe_api_key: str,
    google_api_key: str,
    label_provider: LabelProvider,
    analytics: AnalyticsBatchConfig,
) -> list[BatchJob]:
    # Every context that owns tables maps them before a job touches the database.
    identity_bootstrap.map_tables()
    labels_bootstrap.map_tables()
    observation_bootstrap.map_tables()
    labeling_bootstrap.map_tables()
    analytics_bootstrap.map_tables()
    agent_bootstrap.map_tables()
    retention_bootstrap.map_tables()
    register_analytics_handlers(get_event_dispatcher())
    jobs = [
        labeling_bootstrap.create_label_proposal_job(
            session_factory,
            typesafe_api_key=typesafe_api_key,
            google_api_key=google_api_key,
            label_provider=label_provider,
            labeling=labeling_bootstrap.Labeling(
                accounts=identity_bootstrap.create_account_directory(),
                labels=labels_bootstrap.create_label_catalog(),
                timeline=observation_bootstrap.create_observation_timeline(),
                dispatcher=get_event_dispatcher(),
                clock=utc_now,
            ),
        ),
        analytics_bootstrap.create_daily_stats_job(
            session_factory,
            config=analytics,
            analytics=analytics_bootstrap.Analytics(
                accounts=identity_bootstrap.create_account_directory(),
                timeline=observation_bootstrap.create_observation_timeline(),
                focus_sessions=observation_bootstrap.create_focus_session_log(),
                confirmations=labeling_bootstrap.create_label_confirmation_directory(),
                clock=utc_now,
            ),
            dispatcher=get_event_dispatcher(),
            clock=utc_now,
        ),
        analytics_bootstrap.create_definition_mark_job(
            session_factory,
            timeline=observation_bootstrap.create_observation_timeline(),
            accounts=identity_bootstrap.create_account_directory(),
            dispatcher=get_event_dispatcher(),
            clock=utc_now,
        ),
        retention_bootstrap.create_account_purge_job(
            session_factory,
            accounts=identity_bootstrap.create_account_directory(),
            eraser=retention_bootstrap.create_account_data_eraser(
                observation=observation_bootstrap.create_observation_purger(
                    devices=identity_bootstrap.create_device_directory()
                ),
                labeling=labeling_bootstrap.create_labeling_purger(),
                agent=agent_bootstrap.create_agent_purger(),
                analytics=analytics_bootstrap.create_analytics_purger(),
                labels=labels_bootstrap.create_label_purger(),
            ),
            dispatcher=get_event_dispatcher(),
            clock=utc_now,
        ),
    ]
    ensure_unique_names(jobs)
    return jobs

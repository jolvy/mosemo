"""Every batch job is registered here; add one to build_jobs and JOB_NAMES."""

from collections.abc import Sequence

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mosemo.agent import bootstrap as agent_bootstrap
from mosemo.analytics import bootstrap as analytics_bootstrap
from mosemo.entrypoints.batch.config import AnalyticsJobsConfig, LabelProposalConfig
from mosemo.identity import bootstrap as identity_bootstrap
from mosemo.labeling import bootstrap as labeling_bootstrap
from mosemo.labels import bootstrap as labels_bootstrap
from mosemo.observation import bootstrap as observation_bootstrap
from mosemo.platform.clock import utc_now
from mosemo.platform.providers import get_event_dispatcher
from mosemo.platform.scheduling import BatchJob
from mosemo.retention import bootstrap as retention_bootstrap
from mosemo.shared.application.events import EventDispatcher

JOB_NAMES = (
    labeling_bootstrap.LABEL_PROPOSAL_JOB_NAME,
    analytics_bootstrap.DAILY_STATS_JOB_NAME,
    analytics_bootstrap.DEFINITION_MARK_JOB_NAME,
    retention_bootstrap.ACCOUNT_PURGE_JOB_NAME,
)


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


def create_label_proposal_job(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    config: LabelProposalConfig,
    redis_client: Redis | None,
) -> BatchJob:
    """Only gemini calls are limited, through `redis_client`."""
    suggester = labeling_bootstrap.create_label_suggester(
        config.label_provider,
        typesafe_api_key=config.typesafe_api_key.get_secret_value(),
        google_api_key=config.google_api_key.get_secret_value(),
    )
    limiter = None
    if config.label_provider == "gemini":
        if redis_client is None:
            raise ValueError("The gemini label provider needs a Redis client")
        limiter = labeling_bootstrap.create_model_call_limiter(
            redis_client, config.gemini_decision_limit()
        )
    return labeling_bootstrap.create_label_proposal_job(
        session_factory,
        suggester=suggester,
        google_api_key=config.google_api_key.get_secret_value(),
        labeling=labeling_bootstrap.Labeling(
            accounts=identity_bootstrap.create_account_directory(),
            labels=labels_bootstrap.create_label_catalog(),
            timeline=observation_bootstrap.create_observation_timeline(),
            dispatcher=get_event_dispatcher(),
            clock=utc_now,
        ),
        limiter=limiter,
    )


def build_jobs(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    label_proposal_config: LabelProposalConfig | None,
    analytics_config: AnalyticsJobsConfig | None,
    redis_client: Redis | None,
) -> list[BatchJob]:
    """A job whose settings are `None` is left out."""
    # Every context that owns tables maps them before a job touches the database.
    identity_bootstrap.map_tables()
    labels_bootstrap.map_tables()
    observation_bootstrap.map_tables()
    labeling_bootstrap.map_tables()
    analytics_bootstrap.map_tables()
    agent_bootstrap.map_tables()
    retention_bootstrap.map_tables()
    register_analytics_handlers(get_event_dispatcher())
    jobs: list[BatchJob] = []
    if label_proposal_config is not None:
        jobs.append(
            create_label_proposal_job(
                session_factory,
                config=label_proposal_config,
                redis_client=redis_client,
            )
        )
    if analytics_config is not None:
        jobs.append(
            analytics_bootstrap.create_daily_stats_job(
                session_factory,
                config=analytics_config.analytics(),
                analytics=analytics_bootstrap.Analytics(
                    accounts=identity_bootstrap.create_account_directory(),
                    timeline=observation_bootstrap.create_observation_timeline(),
                    focus_sessions=observation_bootstrap.create_focus_session_log(),
                    confirmations=labeling_bootstrap.create_label_confirmation_directory(),
                    clock=utc_now,
                ),
                dispatcher=get_event_dispatcher(),
                clock=utc_now,
            )
        )
    jobs += [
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

"""Bounded context object graphs that the API process builds once at startup."""

from mosemo.agent import bootstrap as agent_bootstrap
from mosemo.analytics import bootstrap as analytics_bootstrap
from mosemo.entrypoints.api.config import get_api_config
from mosemo.identity import bootstrap as identity_bootstrap
from mosemo.labeling import bootstrap as labeling_bootstrap
from mosemo.labels import bootstrap as labels_bootstrap
from mosemo.observation import bootstrap as observation_bootstrap
from mosemo.platform.clock import utc_now
from mosemo.platform.database.engine import get_session_factory
from mosemo.platform.providers import get_event_dispatcher
from mosemo.platform.redis.client import create_redis_client
from mosemo.shared.application.events import EventDispatcher


def register_analytics_handlers(dispatcher: EventDispatcher) -> None:
    """Subscribe analytics with collaborators built for this process."""
    analytics_bootstrap.register_handlers(
        dispatcher,
        timeline=observation_bootstrap.create_observation_timeline(),
        accounts=identity_bootstrap.create_account_directory(),
        focus_sessions=observation_bootstrap.create_focus_session_log(),
        clock=utc_now,
    )


identity_bootstrap.map_tables()
labels_bootstrap.map_tables()
observation_bootstrap.map_tables()
labeling_bootstrap.map_tables()
analytics_bootstrap.map_tables()
agent_bootstrap.map_tables()
labels_bootstrap.register_handlers(get_event_dispatcher())
register_analytics_handlers(get_event_dispatcher())

# Closed by the app lifespan; creating it does not connect.
REDIS = create_redis_client(get_api_config().redis_url.get_secret_value())
IDENTITY = identity_bootstrap.Identity(
    dispatcher=get_event_dispatcher(),
    clock=utc_now,
    config=get_api_config().identity(),
    redis_client=REDIS,
)
LABELS = labels_bootstrap.Labels(accounts=IDENTITY.account_directory)
OBSERVATION = observation_bootstrap.Observation(
    accounts=IDENTITY.account_directory,
    devices=IDENTITY.device_directory,
    labels=LABELS.label_catalog,
    dispatcher=get_event_dispatcher(),
    clock=utc_now,
)
OBSERVATION_ACCEPTANCE = observation_bootstrap.ObservationAcceptance(
    accounts=IDENTITY.account_directory,
    devices=IDENTITY.device_directory,
    dispatcher=get_event_dispatcher(),
    clock=utc_now,
    outage=get_api_config().outage.period(),
)
LABELING = labeling_bootstrap.Labeling(
    accounts=IDENTITY.account_directory,
    labels=LABELS.label_catalog,
    timeline=OBSERVATION.observation_timeline,
    dispatcher=get_event_dispatcher(),
    clock=utc_now,
)
ANALYTICS = analytics_bootstrap.Analytics(
    accounts=IDENTITY.account_directory,
    timeline=OBSERVATION.observation_timeline,
    focus_sessions=observation_bootstrap.create_focus_session_log(),
    confirmations=labeling_bootstrap.create_label_confirmation_directory(),
    clock=utc_now,
)
AGENT = agent_bootstrap.AgentQuestions(
    accounts=IDENTITY.account_directory,
    labels=LABELS.label_catalog,
    lookups=agent_bootstrap.create_activity_lookups(
        accounts=IDENTITY.account_directory,
        lapses=ANALYTICS.period_lapses,
        stats=ANALYTICS.period_stats,
        clock=utc_now,
    ),
    sessions=get_session_factory(),
    clock=utc_now,
)
AGENT_CONFIG = get_api_config().agent_config()

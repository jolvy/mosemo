from fastapi import APIRouter

from mosemo.agent import bootstrap as agent_bootstrap
from mosemo.entrypoints.api.activity_batches import get_batch_publisher
from mosemo.entrypoints.api.contexts import (
    AGENT,
    AGENT_CONFIG,
    ANALYTICS,
    IDENTITY,
    LABELING,
    LABELS,
    OBSERVATION,
)
from mosemo.platform.database.engine import get_session_factory
from mosemo.platform.providers import get_event_dispatcher
from mosemo.shared.errors import CommonErrorCode
from mosemo.shared.openapi import api_error_responses

v1_api_router = APIRouter(
    prefix="/api/v1",
    responses=api_error_responses(
        CommonErrorCode.REQUEST_ROUTE_NOT_FOUND,
        CommonErrorCode.REQUEST_METHOD_NOT_ALLOWED,
        CommonErrorCode.INTERNAL_SERVER_ERROR,
    ),
)

v1_api_router.include_router(IDENTITY.auth_router(), prefix="/auth", tags=["auth"])
v1_api_router.include_router(IDENTITY.accounts_router(), tags=["accounts"])
v1_api_router.include_router(
    OBSERVATION.activities_router(get_batch_publisher=get_batch_publisher),
    tags=["activities"],
)
v1_api_router.include_router(LABELING.router(), tags=["activities"])
v1_api_router.include_router(LABELS.router(), tags=["labels"])
v1_api_router.include_router(IDENTITY.devices_router(), tags=["devices"])

v1_api_router.include_router(
    OBSERVATION.focus_sessions_router(), tags=["focus-sessions"]
)
v1_api_router.include_router(
    ANALYTICS.router(), prefix="/analytics", tags=["analytics"]
)
v1_api_router.include_router(
    AGENT.router(
        model=AGENT_CONFIG.answer_model(),
        usage=agent_bootstrap.AlwaysAllowUsagePolicy(),
        settings=AGENT_CONFIG.question_settings(),
        dispatcher=get_event_dispatcher(),
        sessions=get_session_factory(),
    ),
    prefix="/agent",
    tags=["agent"],
)

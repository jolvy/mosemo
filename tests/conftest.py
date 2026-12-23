from pathlib import Path

import pytest
from hypothesis import settings

from mosemo.agent import bootstrap as agent_bootstrap
from mosemo.entrypoints.api.config import ApiConfig
from mosemo.identity import bootstrap as identity_bootstrap
from mosemo.identity.bootstrap import IdentityConfig
from mosemo.labels import bootstrap as labels_bootstrap
from mosemo.observation import bootstrap as observation_bootstrap
from mosemo.retention import bootstrap as retention_bootstrap
from mosemo.shared.application.events import EventDispatcher
from tests.support.identity import sign_up_dispatcher

# Shared fixtures defined in tests/support.
pytest_plugins = ["tests.support.acceptance"]

# Property tests are reproducible: fixed derivation, no example database, no deadline.
settings.register_profile("mosemo", derandomize=True, database=None, deadline=None)
settings.load_profile("mosemo")

# Tests use the entities without an assembly root, so map them as the roots do.
identity_bootstrap.map_tables()
labels_bootstrap.map_tables()
observation_bootstrap.map_tables()
agent_bootstrap.map_tables()
retention_bootstrap.map_tables()

# Container fixtures in tests/integration/conftest.py and tests/e2e/conftest.py
# and the markers they imply.
CONTAINER_MARKERS = {
    "integration_database_url": "requires_db",
    "integration_kafka_broker": "requires_kafka",
    "integration_redis_url": "requires_redis",
    # FI-7 restarts a PostgreSQL container of its own.
    "restartable_database": "requires_db",
    "e2e_database_url": "requires_db",
    "e2e_kafka_broker": "requires_kafka",
    "e2e_redis_url": "requires_redis",
}
# Every test under tests/e2e/ is an E2E test, marked by its path.
E2E_ROOT = Path(__file__).parent / "e2e"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if item.path.is_relative_to(E2E_ROOT):
            item.add_marker("e2e")
        fixtures = getattr(item, "fixturenames", ())
        for fixture, marker in CONTAINER_MARKERS.items():
            if fixture in fixtures:
                item.add_marker(marker)


@pytest.fixture
def api_config() -> ApiConfig:
    return ApiConfig(
        app_env="test",
        kakao={
            "REST_API_KEY": "test-rest-api-key",
            "CLIENT_SECRET": "test-client-secret",
            "REDIRECT_URI": "http://localhost:8000/api/v1/auth/kakao/callback",
        },
        auth={
            "JWT_SECRET_KEY": "test-jwt-secret-key-that-is-at-least-32-bytes",
            "MACOS_CALLBACK_URI": "com.example.mosemo:/auth/callback",
        },
        agent={"MODEL": "openai:fake-model"},
        redis_url="redis://localhost:6379/0",
    )


@pytest.fixture
def identity_config(api_config: ApiConfig) -> IdentityConfig:
    return api_config.identity()


@pytest.fixture
def sign_up_events() -> EventDispatcher:
    """Dispatcher for sign-up use cases called outside the app (default labels)."""
    return sign_up_dispatcher()

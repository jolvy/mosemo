"""Production serves no API documentation; probes use /health."""

from collections.abc import Iterator

import httpx2
import pytest

from mosemo.entrypoints.api.config import get_api_config

ENVIRONMENT = {
    "DB_DATABASE": "mosemo_docs",
    "DB_USER": "mosemo",
    "DB_PASSWORD": "mosemo",
    "DB_HOST": "localhost",
    "DB_PORT": "5432",
    "KAKAO_REST_API_KEY": "docs-placeholder",
    "KAKAO_CLIENT_SECRET": "docs-placeholder",
    "KAKAO_REDIRECT_URI": "http://localhost:8000/api/v1/auth/kakao/callback",
    "AUTH_JWT_SECRET_KEY": "docs-placeholder-key-at-least-32-bytes",
    "AUTH_MACOS_CALLBACK_URI": "com.example.mosemo:/auth/callback",
    "AGENT_MODEL": "openai:fake-model",
    "REDIS_URL": "redis://localhost:6379/0",
}
DOCUMENTATION_PATHS = ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"]

pytestmark = pytest.mark.asyncio


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    get_api_config.cache_clear()
    yield monkeypatch
    get_api_config.cache_clear()


async def _statuses(app_env: str, environment: pytest.MonkeyPatch) -> dict[str, int]:
    environment.setenv("MOSEMO_ENV", app_env)

    from mosemo.entrypoints.api.main import create_app

    get_api_config.cache_clear()
    transport = httpx2.ASGITransport(app=create_app())
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as c:
        return {
            path: (await c.get(path)).status_code
            for path in [*DOCUMENTATION_PATHS, "/health"]
        }


async def test_production_hides_documentation_and_serves_health(
    environment: pytest.MonkeyPatch,
) -> None:
    statuses = await _statuses("prod", environment)

    assert statuses == dict.fromkeys(DOCUMENTATION_PATHS, 404) | {"/health": 200}


async def test_other_environments_serve_documentation_and_health(
    environment: pytest.MonkeyPatch,
) -> None:
    statuses = await _statuses("local", environment)

    assert statuses == dict.fromkeys([*DOCUMENTATION_PATHS, "/health"], 200)

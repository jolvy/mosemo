"""Each process validates only its own settings, when it starts."""

import argparse
import os
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from mosemo.entrypoints.batch.config import (
    get_analytics_jobs_config,
    get_label_proposal_config,
)
from mosemo.entrypoints.consumer.config import get_consumer_config
from mosemo.platform.database.config import get_database_settings

ROOT = Path(__file__).resolve().parents[3]
SETTINGS_PREFIXES = (
    "DB_",
    "BATCH_",
    "MOSEMO_ENV",
    "KAKAO_",
    "AUTH_",
    "TYPESAFE_",
    "AGENT_",
    "GOOGLE_",
    "LABEL_",
    "REDIS_",
    "GEMINI_",
    "OUTAGE_",
)
API_ENVIRONMENT = runpy.run_path(str(ROOT / "scripts/export_openapi.py"))[
    "EXPORT_ENVIRONMENT"
]
DATABASE_ENVIRONMENT = {
    name: value for name, value in API_ENVIRONMENT.items() if name.startswith("DB_")
}


def only(values: dict[str, str]) -> dict[str, str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(SETTINGS_PREFIXES)
    }
    return environment | values


def run_python(*arguments: str, environment: dict[str, str]):
    return subprocess.run(
        [sys.executable, *arguments],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


SETTINGS_GETTERS = (
    get_database_settings,
    get_consumer_config,
    get_label_proposal_config,
    get_analytics_jobs_config,
)


@pytest.fixture(autouse=True)
def fresh_settings():
    for getter in SETTINGS_GETTERS:
        getter.cache_clear()
    yield
    for getter in SETTINGS_GETTERS:
        getter.cache_clear()


def test_migrations_run_with_only_db_variables() -> None:
    # Offline (--sql) mode loads env.py and the DSN without a database; stop at
    # the first revision because later ones backfill data from a live connection.
    result = run_python(
        "-m",
        "alembic",
        "upgrade",
        "44f2c8ca846b",
        "--sql",
        environment=only(DATABASE_ENVIRONMENT),
    )

    assert result.returncode == 0, result.stderr
    assert "CREATE TABLE" in result.stdout


@pytest.mark.parametrize(
    "missing",
    [
        "MOSEMO_ENV",
        "KAKAO_REST_API_KEY",
        "AUTH_JWT_SECRET_KEY",
        "DB_HOST",
        "AGENT_MODEL",
    ],
)
def test_api_fails_at_startup_without_a_required_variable(missing: str) -> None:
    values = {name: value for name, value in API_ENVIRONMENT.items() if name != missing}

    result = run_python(
        "-c", "import mosemo.entrypoints.api.main", environment=only(values)
    )

    assert result.returncode != 0
    assert "ValidationError" in result.stderr


def test_api_starts_with_its_variables() -> None:
    result = run_python(
        "-c", "import mosemo.entrypoints.api.main", environment=only(API_ENVIRONMENT)
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("typesafe_api_key", [None, ""])
async def test_batch_rejects_typesafe_api_key_before_building_jobs(
    monkeypatch: pytest.MonkeyPatch, typesafe_api_key: str | None
) -> None:
    from mosemo.entrypoints.batch.__main__ import run

    for name, value in DATABASE_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "fake-google-api-key")
    if typesafe_api_key is not None:
        monkeypatch.setenv("TYPESAFE_API_KEY", typesafe_api_key)
    build_jobs = Mock()
    get_engine = Mock()
    monkeypatch.setattr("mosemo.entrypoints.batch.registry.build_jobs", build_jobs)
    monkeypatch.setattr("mosemo.platform.database.engine.get_engine", get_engine)

    with pytest.raises(ValidationError, match="TYPESAFE_API_KEY"):
        await run(argparse.Namespace(command="serve"))

    build_jobs.assert_not_called()
    get_engine.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("google_api_key", [None, ""])
async def test_batch_rejects_google_api_key_before_building_jobs(
    monkeypatch: pytest.MonkeyPatch, google_api_key: str | None
) -> None:
    """AC-6."""
    from mosemo.entrypoints.batch.__main__ import run

    for name, value in DATABASE_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("TYPESAFE_API_KEY", "fake-typesafe-api-key")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    if google_api_key is not None:
        monkeypatch.setenv("GOOGLE_API_KEY", google_api_key)
    build_jobs = Mock()
    get_engine = Mock()
    monkeypatch.setattr("mosemo.entrypoints.batch.registry.build_jobs", build_jobs)
    monkeypatch.setattr("mosemo.platform.database.engine.get_engine", get_engine)

    with pytest.raises(ValidationError, match="GOOGLE_API_KEY"):
        await run(argparse.Namespace(command="serve"))

    build_jobs.assert_not_called()
    get_engine.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["consumer", "batch"])
async def test_entrypoint_rejects_missing_db_variables_at_startup(
    monkeypatch: pytest.MonkeyPatch, entrypoint: str
) -> None:
    from mosemo.entrypoints.batch.__main__ import run as run_batch
    from mosemo.entrypoints.consumer.__main__ import run as run_consumer

    for name in list(os.environ):
        if name.startswith("DB_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("TYPESAFE_API_KEY", "fake-typesafe-api-key")
    monkeypatch.setenv("GOOGLE_API_KEY", "fake-google-api-key")
    get_engine = Mock()
    monkeypatch.setattr("mosemo.platform.database.engine.get_engine", get_engine)

    start = (
        run_consumer()
        if entrypoint == "consumer"
        else run_batch(argparse.Namespace(command="serve"))
    )

    with pytest.raises(ValidationError):
        await start

    get_engine.assert_not_called()


def use_batch_environment(
    monkeypatch: pytest.MonkeyPatch, values: dict[str, str]
) -> None:
    for name in list(os.environ):
        if name.startswith(SETTINGS_PREFIXES):
            monkeypatch.delenv(name)
    for name, value in (
        DATABASE_ENVIRONMENT
        | {"TYPESAFE_API_KEY": "fake-typesafe-api-key"}
        | {"GOOGLE_API_KEY": "fake-google-api-key"}
        | values
    ).items():
        monkeypatch.setenv(name, value)


@pytest.mark.asyncio
async def test_batch_with_gemini_rejects_a_missing_redis_url_before_building_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TC-5 (AC-4)."""
    from mosemo.entrypoints.batch.__main__ import run

    use_batch_environment(monkeypatch, {"LABEL_PROVIDER": "gemini"})
    build_jobs = Mock()
    get_engine = Mock()
    monkeypatch.setattr("mosemo.entrypoints.batch.registry.build_jobs", build_jobs)
    monkeypatch.setattr("mosemo.platform.database.engine.get_engine", get_engine)

    with pytest.raises(ValidationError, match="REDIS_URL"):
        await run(argparse.Namespace(command="serve"))

    build_jobs.assert_not_called()
    get_engine.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("values", "makes_client"),
    [
        ({}, False),
        ({"REDIS_URL": "redis://localhost:6379/0"}, False),
        ({"LABEL_PROVIDER": "gemini", "REDIS_URL": "redis://localhost:6379/0"}, True),
    ],
)
async def test_batch_makes_a_redis_client_only_for_gemini_and_closes_it(
    monkeypatch: pytest.MonkeyPatch, values: dict[str, str], *, makes_client: bool
) -> None:
    """TC-5 (AC-4): jev runs without Redis."""
    from mosemo.entrypoints.batch.__main__ import run

    use_batch_environment(monkeypatch, values)
    build_jobs = Mock(return_value=[])
    redis_client = Mock(aclose=AsyncMock())
    create_redis_client = Mock(return_value=redis_client)
    monkeypatch.setattr("mosemo.entrypoints.batch.registry.build_jobs", build_jobs)
    monkeypatch.setattr(
        "mosemo.platform.redis.client.create_redis_client", create_redis_client
    )
    monkeypatch.setattr(
        "mosemo.platform.database.engine.get_engine",
        Mock(return_value=Mock(dispose=AsyncMock())),
    )
    monkeypatch.setattr("mosemo.platform.database.engine.get_session_factory", Mock())

    assert await run(argparse.Namespace(command="run", job_name="label-proposals")) == 2

    passed = build_jobs.call_args.kwargs["redis_client"]
    if makes_client:
        create_redis_client.assert_called_once_with("redis://localhost:6379/0")
        assert passed is redis_client
        redis_client.aclose.assert_awaited_once()
    else:
        create_redis_client.assert_not_called()
        assert passed is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("job_name", "unrelated", "reads_label", "reads_analytics"),
    [
        (
            "analytics-daily-stats",
            {"LABEL_PROVIDER": "gemini"},
            False,
            True,
        ),
        ("analytics-definition-mark", {"LABEL_PROVIDER": "openai"}, False, False),
        (
            "retention-account-purge",
            {"ANALYTICS_REPROCESS_PER_RUN": "-1"},
            False,
            False,
        ),
        ("label-proposals", {"ANALYTICS_REPROCESS_PER_RUN": "-1"}, True, False),
    ],
)
async def test_batch_run_reads_only_the_settings_of_its_job(
    monkeypatch: pytest.MonkeyPatch,
    job_name: str,
    unrelated: dict[str, str],
    *,
    reads_label: bool,
    reads_analytics: bool,
) -> None:
    from mosemo.entrypoints.batch.__main__ import run

    use_batch_environment(monkeypatch, unrelated)
    if not reads_label:
        monkeypatch.delenv("TYPESAFE_API_KEY")
        monkeypatch.delenv("GOOGLE_API_KEY")
    build_jobs = Mock(return_value=[])
    monkeypatch.setattr("mosemo.entrypoints.batch.registry.build_jobs", build_jobs)
    monkeypatch.setattr(
        "mosemo.platform.database.engine.get_engine",
        Mock(return_value=Mock(dispose=AsyncMock())),
    )
    monkeypatch.setattr("mosemo.platform.database.engine.get_session_factory", Mock())

    assert await run(argparse.Namespace(command="run", job_name=job_name)) == 2

    configs = build_jobs.call_args.kwargs
    assert (configs["label_proposal_config"] is not None) is reads_label
    assert (configs["analytics_config"] is not None) is reads_analytics


def test_a_batch_that_fails_to_start_does_not_print_the_redis_url() -> None:
    """TC-5 (AC-4): a bad limit with a password in `REDIS_URL`."""
    url = "redis://:redis-url-secret@redis.internal:6379/0"
    result = run_python(
        "-m",
        "mosemo.entrypoints.batch",
        "run",
        "label-proposals",
        environment=only(
            DATABASE_ENVIRONMENT
            | {
                "TYPESAFE_API_KEY": "fake-typesafe-api-key",
                "GOOGLE_API_KEY": "fake-google-api-key",
                "LABEL_PROVIDER": "gemini",
                "REDIS_URL": url,
                "GEMINI_DECISION_REQUESTS_PER_MINUTE": "0",
            }
        ),
    )

    assert result.returncode != 0
    assert "Batch job process failed" in result.stderr
    assert "redis-url-secret" not in result.stdout + result.stderr


PRINT_OUTAGE_PERIODS = """
import mosemo.entrypoints.api.main
from mosemo.entrypoints.api.contexts import OBSERVATION_ACCEPTANCE as acceptance

for use_case in (
    acceptance.accept_activity_batch,
    acceptance.process_legacy_activity_batch,
    acceptance.start_focus_session,
):
    outage = use_case._acceptance_clock().outage
    print(outage.start.isoformat(), outage.end.isoformat())
"""


def test_api_starts_with_an_outage_period_that_every_acceptance_use_case_reads() -> (
    None
):
    start, end = "2026-12-20T00:00:00+09:00", "2026-12-23T00:00:00+09:00"

    result = run_python(
        "-c",
        PRINT_OUTAGE_PERIODS,
        environment=only(API_ENVIRONMENT | {"OUTAGE_START": start, "OUTAGE_END": end}),
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"{start} {end}"] * 3


def test_api_fails_at_startup_with_an_invalid_outage_period() -> None:
    result = run_python(
        "-c",
        "import mosemo.entrypoints.api.main",
        environment=only(API_ENVIRONMENT | {"OUTAGE_START": "20261220"}),
    )

    assert result.returncode != 0
    assert "ValidationError" in result.stderr
    assert "OUTAGE" in result.stderr

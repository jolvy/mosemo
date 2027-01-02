from datetime import time, timedelta
from unittest.mock import Mock

import pytest
from pydantic import SecretStr
from redis.asyncio import Redis

from mosemo.entrypoints.batch.config import AnalyticsJobsConfig, LabelProposalConfig
from mosemo.entrypoints.batch.registry import (
    JOB_NAMES,
    build_jobs,
    ensure_unique_names,
)
from mosemo.labeling import bootstrap as labeling_bootstrap
from mosemo.labeling.bootstrap import LabelProvider
from mosemo.labeling.infrastructure.model_call_limits import (
    ModelRateLimit,
    RedisModelCallLimiter,
)
from mosemo.labeling.infrastructure.suggestions import (
    GeminiLabelSuggester,
    JevLabelSuggester,
)
from mosemo.platform.redis.client import create_redis_client
from mosemo.platform.scheduling import BatchJob

REDIS_URL = "redis://localhost:6379/0"


def config(
    label_provider: LabelProvider = "jev",
    *,
    typesafe_api_key: str = "ts-fake-key",
    google_api_key: str = "google-fake-key",
    requests_per_minute: int = 150,
    input_tokens_per_minute: int = 40_000,
) -> LabelProposalConfig:
    """Settings built without validation or the environment, so malformed keys
    reach the registry."""
    return LabelProposalConfig.model_construct(
        typesafe_api_key=SecretStr(typesafe_api_key),
        google_api_key=SecretStr(google_api_key),
        label_provider=label_provider,
        gemini_decision_requests_per_minute=requests_per_minute,
        gemini_decision_input_tokens_per_minute=input_tokens_per_minute,
    )


async def noop() -> None:
    pass


def build(
    label_proposal_config: LabelProposalConfig | None,
    *,
    redis_client: Redis | None = None,
) -> list[BatchJob]:
    return build_jobs(
        Mock(),
        label_proposal_config=label_proposal_config,
        analytics_config=AnalyticsJobsConfig.model_construct(),
        redis_client=redis_client,
    )


def jobs_by_name(label_provider: LabelProvider = "jev") -> dict[str, BatchJob]:
    jobs = build(
        config(label_provider),
        redis_client=create_redis_client(REDIS_URL)
        if label_provider == "gemini"
        else None,
    )
    return {job.name: job for job in jobs}


def test_registry_includes_the_label_proposal_job() -> None:
    job = jobs_by_name()["label-proposals"]

    assert job.schedule is not None
    assert job.schedule.run_on_start is True
    assert job.schedule.interval == timedelta(minutes=5)


def test_registry_includes_the_analytics_jobs() -> None:
    jobs = jobs_by_name()

    daily = jobs["analytics-daily-stats"]
    assert daily.schedule is not None
    assert daily.schedule.run_on_start is True
    assert daily.schedule.interval == timedelta(minutes=5)
    # The definition marks run only by hand.
    assert jobs["analytics-definition-mark"].schedule is None
    assert set(jobs) == {
        "label-proposals",
        "analytics-daily-stats",
        "analytics-definition-mark",
        "retention-account-purge",
    }


def test_job_names_list_every_job_the_registry_builds() -> None:
    assert tuple(jobs_by_name()) == JOB_NAMES


def test_jobs_without_settings_are_built_when_no_settings_are_given() -> None:
    jobs = build_jobs(
        Mock(), label_proposal_config=None, analytics_config=None, redis_client=None
    )

    assert [job.name for job in jobs] == [
        "analytics-definition-mark",
        "retention-account-purge",
    ]


def test_registry_includes_the_account_purge_job_daily_and_on_start() -> None:
    """TC-13: the purge runs at 19:00 UTC (04:00 KST) daily and once on start."""
    job = jobs_by_name()["retention-account-purge"]

    assert job.schedule is not None
    assert job.schedule.run_on_start is True
    assert job.schedule.time_of_day == time(19, 0)
    assert job.schedule.interval is None


def test_registry_rejects_a_malformed_key_without_its_value() -> None:
    with pytest.raises(ValueError, match="TYPESAFE_API_KEY") as raised:
        build(config(typesafe_api_key=" ts-fake-key"))

    assert "ts-fake-key" not in str(raised.value)


@pytest.mark.parametrize("key", ["", " google-fake-key", "google-fake-키", "a\nb"])
def test_registry_rejects_a_malformed_google_key_without_its_value(key: str) -> None:
    """AC-6: the embedder is built with the job, before its first run."""
    with pytest.raises(ValueError, match="GOOGLE_API_KEY") as raised:
        build(config(google_api_key=key))

    assert "google-fake" not in str(raised.value)


@pytest.mark.parametrize(
    ("label_provider", "suggester_type"),
    [("jev", JevLabelSuggester), ("gemini", GeminiLabelSuggester)],
)
def test_the_label_proposal_job_uses_the_chosen_label_provider(
    monkeypatch: pytest.MonkeyPatch,
    label_provider: LabelProvider,
    suggester_type: type,
) -> None:
    """AC-4."""
    suggesters = spy_label_proposals(monkeypatch)

    assert "label-proposals" in jobs_by_name(label_provider)
    ((suggester, _),) = suggesters
    assert type(suggester) is suggester_type


def spy_label_proposals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, object]]:
    """The suggester and limiter of each `label_proposals` call."""
    label_proposals = labeling_bootstrap.Labeling.label_proposals
    calls: list[tuple[object, object]] = []

    def spy(labeling, suggester, embedder, *, limiter=None):
        calls.append((suggester, limiter))
        return label_proposals(labeling, suggester, embedder, limiter=limiter)

    monkeypatch.setattr(labeling_bootstrap.Labeling, "label_proposals", spy)
    return calls


def test_gemini_calls_go_through_the_configured_model_call_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TC-5 (AC-4): distinct limit values show which setting went where."""
    calls = spy_label_proposals(monkeypatch)
    redis_client = create_redis_client(REDIS_URL)

    build(
        config(
            "gemini",
            requests_per_minute=7,
            input_tokens_per_minute=7000,
        ),
        redis_client=redis_client,
    )

    ((_, limiter),) = calls
    assert isinstance(limiter, RedisModelCallLimiter)
    assert limiter.model == "gemini-decision-2"
    assert limiter.limit == ModelRateLimit(requests=7, input_tokens=7000)


def test_jev_calls_are_not_limited_and_need_no_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TC-5 (AC-4)."""
    calls = spy_label_proposals(monkeypatch)

    jobs = build(config("jev"))

    assert "label-proposals" in {job.name for job in jobs}
    assert [limiter for _, limiter in calls] == [None]


def test_gemini_without_a_redis_client_is_rejected() -> None:
    with pytest.raises(ValueError, match="Redis client"):
        build(config("gemini"))


def test_the_gemini_provider_does_not_build_the_jev_suggester() -> None:
    """The TypeSafe key stays required in settings but is not used by Gemini."""
    jobs = build(
        config("gemini", typesafe_api_key=" ts-fake-key"),
        redis_client=create_redis_client(REDIS_URL),
    )

    assert "label-proposals" in {job.name for job in jobs}


def test_duplicate_job_names_are_rejected() -> None:
    with pytest.raises(ValueError, match="same"):
        ensure_unique_names([BatchJob("same", noop), BatchJob("same", noop)])

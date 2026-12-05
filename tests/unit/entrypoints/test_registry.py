from datetime import time, timedelta
from unittest.mock import Mock

import pytest

from mosemo.analytics.bootstrap import AnalyticsBatchConfig
from mosemo.entrypoints.batch.registry import build_jobs, ensure_unique_names
from mosemo.platform.scheduling import BatchJob

ANALYTICS = AnalyticsBatchConfig(reprocess_per_run=600)


async def noop() -> None:
    pass


def jobs_by_name() -> dict[str, BatchJob]:
    jobs = build_jobs(
        Mock(),
        typesafe_api_key="ts-fake-key",
        google_api_key="google-fake-key",
        analytics=ANALYTICS,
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


def test_registry_includes_the_account_purge_job_daily_and_on_start() -> None:
    """TC-13: the purge runs at 19:00 UTC (04:00 KST) daily and once on start."""
    job = jobs_by_name()["retention-account-purge"]

    assert job.schedule is not None
    assert job.schedule.run_on_start is True
    assert job.schedule.time_of_day == time(19, 0)
    assert job.schedule.interval is None


def test_registry_rejects_a_malformed_key_without_its_value() -> None:
    with pytest.raises(ValueError, match="TYPESAFE_API_KEY") as raised:
        build_jobs(
            Mock(),
            typesafe_api_key=" ts-fake-key",
            google_api_key="google-fake-key",
            analytics=ANALYTICS,
        )

    assert "ts-fake-key" not in str(raised.value)


@pytest.mark.parametrize("key", ["", " google-fake-key", "google-fake-키", "a\nb"])
def test_registry_rejects_a_malformed_google_key_without_its_value(key: str) -> None:
    """AC-6: the embedder is built with the job, before its first run."""
    with pytest.raises(ValueError, match="GOOGLE_API_KEY") as raised:
        build_jobs(
            Mock(),
            typesafe_api_key="ts-fake-key",
            google_api_key=key,
            analytics=ANALYTICS,
        )

    assert "google-fake" not in str(raised.value)


def test_duplicate_job_names_are_rejected() -> None:
    with pytest.raises(ValueError, match="same"):
        ensure_unique_names([BatchJob("same", noop), BatchJob("same", noop)])

"""Settings that the batch job process reads and validates at startup.

Each class belongs to one job, so `run JOB_NAME` checks only that job's settings.
"""

from functools import cache
from pathlib import Path
from typing import Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from mosemo.analytics.bootstrap import AnalyticsBatchConfig
from mosemo.labeling.bootstrap import LabelProvider, ModelRateLimit

DEFAULT_REPROCESS_PER_RUN = 600  # an assumption until measured (ADR 0016)
# Below the free tier's 200 requests and 50,000 input tokens a minute per
# Google project, so a reservation estimate under the actual count stays inside.
DEFAULT_GEMINI_DECISION_REQUESTS_PER_MINUTE = 150
DEFAULT_GEMINI_DECISION_INPUT_TOKENS_PER_MINUTE = 40_000


class LabelProposalConfig(BaseSettings):
    typesafe_api_key: SecretStr = Field(
        min_length=1, validation_alias="TYPESAFE_API_KEY"
    )
    google_api_key: SecretStr = Field(min_length=1, validation_alias="GOOGLE_API_KEY")
    label_provider: LabelProvider = Field("jev", validation_alias="LABEL_PROVIDER")
    # Required only for gemini, whose call limits every batch process shares.
    redis_url: SecretStr | None = Field(
        None, min_length=1, validation_alias="REDIS_URL"
    )
    gemini_decision_requests_per_minute: int = Field(
        DEFAULT_GEMINI_DECISION_REQUESTS_PER_MINUTE,
        ge=1,
        validation_alias="GEMINI_DECISION_REQUESTS_PER_MINUTE",
    )
    gemini_decision_input_tokens_per_minute: int = Field(
        DEFAULT_GEMINI_DECISION_INPUT_TOKENS_PER_MINUTE,
        ge=1000,
        validation_alias="GEMINI_DECISION_INPUT_TOKENS_PER_MINUTE",
    )

    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        populate_by_name=True,
        # The whole-model check below would otherwise show the raw input,
        # keys included.
        hide_input_in_errors=True,
    )

    @model_validator(mode="after")
    def require_redis_for_gemini(self) -> Self:
        if self.label_provider == "gemini" and self.redis_url is None:
            raise ValueError("REDIS_URL is required when LABEL_PROVIDER is gemini")
        return self

    def gemini_decision_limit(self) -> ModelRateLimit:
        return ModelRateLimit(
            requests=self.gemini_decision_requests_per_minute,
            input_tokens=self.gemini_decision_input_tokens_per_minute,
        )


class AnalyticsJobsConfig(BaseSettings):
    analytics_reprocess_per_run: int = Field(
        DEFAULT_REPROCESS_PER_RUN, ge=0, validation_alias="ANALYTICS_REPROCESS_PER_RUN"
    )
    # Test-only: comma-separated wait point names and the directory of their
    # signal files. Production settings never set them.
    analytics_test_wait_points: str = Field(
        "", validation_alias="ANALYTICS_TEST_WAIT_POINTS"
    )
    analytics_test_wait_directory: Path | None = Field(
        None, validation_alias="ANALYTICS_TEST_WAIT_DIRECTORY"
    )

    model_config = SettingsConfigDict(populate_by_name=True)

    def analytics(self) -> AnalyticsBatchConfig:
        names = self.analytics_test_wait_points.split(",")
        return AnalyticsBatchConfig(
            reprocess_per_run=self.analytics_reprocess_per_run,
            test_wait_points=frozenset(name.strip() for name in names if name.strip()),
            test_wait_directory=self.analytics_test_wait_directory,
        )


@cache
def get_label_proposal_config() -> LabelProposalConfig:
    return LabelProposalConfig()


@cache
def get_analytics_jobs_config() -> AnalyticsJobsConfig:
    return AnalyticsJobsConfig()

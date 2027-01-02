import os
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from mosemo.agent.bootstrap import (
    AgentConfig,
    PydanticAIAnswerModel,
    QuestionSettings,
)
from mosemo.entrypoints.api.config import ApiConfig, AuthSettings
from mosemo.entrypoints.batch.config import AnalyticsJobsConfig, LabelProposalConfig
from mosemo.entrypoints.consumer.config import ConsumerConfig
from mosemo.identity.bootstrap import IdentityConfig
from mosemo.platform.database.config import DatabaseSettings
from mosemo.platform.messaging.config import BatchDeliveryConfig

DATABASE_ENVIRONMENT = {
    "DB_DATABASE": "mosemo_test",
    "DB_USER": "mosemo",
    "DB_PASSWORD": "test-db-password",
    "DB_HOST": "db.internal",
    "DB_PORT": "6543",
}
BATCH_ENVIRONMENT = {
    "BATCH_ENABLED": "false",
    "BATCH_TOPIC": "test.custom.activities",
    "BATCH_BOOTSTRAP_SERVERS": "broker-a:9092,broker-b:9092",
    "BATCH_GROUP_ID": "test.activity-batches",
}
API_ENVIRONMENT = {
    "MOSEMO_ENV": "prod",
    "KAKAO_REST_API_KEY": "test-rest-api-key",
    "KAKAO_CLIENT_SECRET": "test-client-secret",
    "KAKAO_REDIRECT_URI": "http://localhost:8000/api/v1/auth/kakao/callback",
    "AUTH_JWT_SECRET_KEY": "test-jwt-secret-key-that-is-at-least-32-bytes",
    "AUTH_JWT_ISSUER": "test-issuer",
    "AUTH_JWT_AUDIENCE": "test-audience",
    "AUTH_ACCESS_TOKEN_TTL_SECONDS": "3600",
    "AUTH_REFRESH_TOKEN_TTL_SECONDS": "86400",
    "AUTH_AUTHORIZATION_CODE_TTL_SECONDS": "30",
    "AUTH_MACOS_CALLBACK_URI": "com.example.mosemo:/auth/callback",
    "AGENT_MODEL": "openai:fake-model",
    "REDIS_URL": "redis://:redis-password@redis.internal:6379/0",
}
BATCH_JOBS_ENVIRONMENT = {
    "TYPESAFE_API_KEY": "ts-fake-key",
    "GOOGLE_API_KEY": "google-fake-key",
}
EVERY_PROCESS_ENVIRONMENT = (
    DATABASE_ENVIRONMENT | BATCH_ENVIRONMENT | API_ENVIRONMENT | BATCH_JOBS_ENVIRONMENT
)
SETTINGS_PREFIXES = (
    "DB_",
    "BATCH_",
    "MOSEMO_ENV",
    "KAKAO_",
    "AUTH_",
    "TYPESAFE_",
    "ANALYTICS_",
    "AGENT_",
    "GOOGLE_",
    "LABEL_",
    "REDIS_",
    "GEMINI_",
    "OUTAGE_",
)


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch):
    """Replace every settings variable with exactly the given ones."""

    def use(values: dict[str, str]) -> None:
        for name in list(os.environ):
            if name.startswith(SETTINGS_PREFIXES):
                monkeypatch.delenv(name)
        for name, value in values.items():
            monkeypatch.setenv(name, value)

    return use


def test_database_settings_read_db_variables(environment) -> None:
    environment(DATABASE_ENVIRONMENT)

    database = DatabaseSettings().database

    assert database.dsn == (
        "postgresql+asyncpg://mosemo:test-db-password@db.internal:6543/mosemo_test"
    )


def test_api_config_reads_api_variables(environment) -> None:
    environment(API_ENVIRONMENT | BATCH_ENVIRONMENT)

    config = ApiConfig()

    assert config.app_env == "prod"
    assert config.kakao.rest_api_key == "test-rest-api-key"
    assert config.kakao.client_secret.get_secret_value() == "test-client-secret"
    assert config.auth.jwt_issuer == "test-issuer"
    assert config.auth.jwt_audience == "test-audience"
    assert config.auth.access_token_ttl_seconds == 3600
    assert config.auth.refresh_token_ttl_seconds == 86400
    assert config.auth.authorization_code_ttl_seconds == 30
    assert (
        config.redis_url.get_secret_value()
        == "redis://:redis-password@redis.internal:6379/0"
    )
    assert "redis-password" not in repr(config)
    assert config.batch_delivery == BatchDeliveryConfig(
        enabled=False,
        topic="test.custom.activities",
        bootstrap_servers="broker-a:9092,broker-b:9092",
        group_id="test.activity-batches",
    )


def test_consumer_and_label_proposal_configs_read_their_variables(environment) -> None:
    environment(BATCH_ENVIRONMENT | BATCH_JOBS_ENVIRONMENT)

    assert ConsumerConfig().batch_delivery.topic == "test.custom.activities"
    assert LabelProposalConfig().typesafe_api_key.get_secret_value() == "ts-fake-key"
    assert LabelProposalConfig().google_api_key.get_secret_value() == "google-fake-key"


@pytest.mark.parametrize(
    ("values", "settings"),
    [
        (DATABASE_ENVIRONMENT | BATCH_ENVIRONMENT, [DatabaseSettings, ConsumerConfig]),
        (
            DATABASE_ENVIRONMENT | BATCH_JOBS_ENVIRONMENT,
            [DatabaseSettings, LabelProposalConfig, AnalyticsJobsConfig],
        ),
        (DATABASE_ENVIRONMENT, [DatabaseSettings, AnalyticsJobsConfig]),
        (DATABASE_ENVIRONMENT, [DatabaseSettings]),
        (
            EVERY_PROCESS_ENVIRONMENT,
            [
                DatabaseSettings,
                ApiConfig,
                ConsumerConfig,
                LabelProposalConfig,
                AnalyticsJobsConfig,
            ],
        ),
    ],
    ids=[
        "consumer",
        "batch",
        "analytics-jobs",
        "migrations",
        "every-process-variable",
    ],
)
def test_each_process_loads_with_only_its_variables(
    environment, values, settings
) -> None:
    environment(values)

    for setting in settings:
        setting()


@pytest.mark.parametrize(
    "missing", ["MOSEMO_ENV", "KAKAO_REST_API_KEY", "AUTH_JWT_SECRET_KEY", "REDIS_URL"]
)
def test_api_config_requires_its_variables(environment, missing: str) -> None:
    environment({k: v for k, v in API_ENVIRONMENT.items() if k != missing})

    with pytest.raises(ValidationError):
        ApiConfig()


@pytest.mark.parametrize("key", [None, ""])
def test_label_proposal_config_rejects_missing_or_empty_typesafe_api_key(
    environment, key: str | None
) -> None:
    values = {"GOOGLE_API_KEY": "google-fake-key"}
    environment(values if key is None else values | {"TYPESAFE_API_KEY": key})

    with pytest.raises(ValidationError, match="TYPESAFE_API_KEY"):
        LabelProposalConfig()


@pytest.mark.parametrize("key", [None, ""])
def test_label_proposal_config_rejects_missing_or_empty_google_api_key(
    environment, key: str | None
) -> None:
    """AC-6."""
    values = {"TYPESAFE_API_KEY": "ts-fake-key"}
    environment(values if key is None else values | {"GOOGLE_API_KEY": key})

    with pytest.raises(ValidationError, match="GOOGLE_API_KEY"):
        LabelProposalConfig()


def test_label_proposal_config_needs_no_label_model_and_hides_the_key(
    environment,
) -> None:
    environment(BATCH_JOBS_ENVIRONMENT | {"LABEL_MODEL": "openai:ignored"})

    config = LabelProposalConfig()

    assert not hasattr(config, "label_model")
    assert "ts-fake-key" not in repr(config)
    assert "google-fake-key" not in repr(config)


def test_label_provider_defaults_to_jev(environment) -> None:
    """AC-1."""
    environment(BATCH_JOBS_ENVIRONMENT)

    assert LabelProposalConfig().label_provider == "jev"


@pytest.mark.parametrize("provider", ["jev", "gemini"])
def test_label_provider_accepts_jev_and_gemini(environment, provider: str) -> None:
    """AC-1."""
    environment(
        BATCH_JOBS_ENVIRONMENT
        | {"LABEL_PROVIDER": provider, "REDIS_URL": "redis://localhost:6379/0"}
    )

    assert LabelProposalConfig().label_provider == provider


@pytest.mark.parametrize("provider", ["", "openai", "Gemini", "jev "])
def test_label_provider_rejects_other_values(environment, provider: str) -> None:
    """AC-1: the process fails at startup."""
    environment(BATCH_JOBS_ENVIRONMENT | {"LABEL_PROVIDER": provider})

    with pytest.raises(ValidationError, match="LABEL_PROVIDER"):
        LabelProposalConfig()


def test_jev_needs_no_redis_url(environment) -> None:
    """TC-5 (AC-4)."""
    environment(BATCH_JOBS_ENVIRONMENT)

    assert LabelProposalConfig().redis_url is None


def test_gemini_requires_a_redis_url(environment) -> None:
    """TC-5 (AC-4): the process fails at startup."""
    environment(BATCH_JOBS_ENVIRONMENT | {"LABEL_PROVIDER": "gemini"})

    with pytest.raises(ValidationError, match="REDIS_URL") as raised:
        LabelProposalConfig()

    assert "google-fake-key" not in str(raised.value)


def test_gemini_reads_a_secret_redis_url(environment) -> None:
    url = "redis://:redis-secret@redis.internal:6379/0"
    environment(BATCH_JOBS_ENVIRONMENT | {"LABEL_PROVIDER": "gemini", "REDIS_URL": url})

    config = LabelProposalConfig()

    assert config.redis_url is not None
    assert config.redis_url.get_secret_value() == url
    assert "redis-secret" not in repr(config)


def test_gemini_decision_limits_default_to_150_requests_and_40000_tokens(
    environment,
) -> None:
    """TC-5 (AC-4)."""
    environment(BATCH_JOBS_ENVIRONMENT)

    limit = LabelProposalConfig().gemini_decision_limit()

    assert (limit.requests, limit.input_tokens) == (150, 40_000)


def test_gemini_decision_limits_read_their_variables(environment) -> None:
    environment(
        BATCH_JOBS_ENVIRONMENT
        | {
            "GEMINI_DECISION_REQUESTS_PER_MINUTE": "1",
            "GEMINI_DECISION_INPUT_TOKENS_PER_MINUTE": "1000",
        }
    )

    limit = LabelProposalConfig().gemini_decision_limit()

    assert (limit.requests, limit.input_tokens) == (1, 1000)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GEMINI_DECISION_REQUESTS_PER_MINUTE", "0"),
        ("GEMINI_DECISION_REQUESTS_PER_MINUTE", "many"),
        ("GEMINI_DECISION_INPUT_TOKENS_PER_MINUTE", "999"),
        ("GEMINI_DECISION_INPUT_TOKENS_PER_MINUTE", "many"),
    ],
)
def test_gemini_decision_limits_reject_invalid_values(
    environment, name: str, value: str
) -> None:
    """TC-5 (AC-4)."""
    environment(BATCH_JOBS_ENVIRONMENT | {name: value})

    with pytest.raises(ValidationError, match=name):
        LabelProposalConfig()


def test_analytics_reprocess_per_run_defaults_to_600(environment) -> None:
    environment({})

    config = AnalyticsJobsConfig().analytics()

    assert config.reprocess_per_run == 600
    assert config.settings().reprocess_per_run == 600


def test_analytics_reprocess_per_run_zero_stops_definition_reprocessing(
    environment,
) -> None:
    environment({"ANALYTICS_REPROCESS_PER_RUN": "0"})

    assert AnalyticsJobsConfig().analytics().reprocess_per_run == 0


@pytest.mark.parametrize("value", ["-1", "many"])
def test_analytics_reprocess_per_run_rejects_negative_and_non_integer(
    environment, value: str
) -> None:
    environment({"ANALYTICS_REPROCESS_PER_RUN": value})

    with pytest.raises(ValidationError):
        AnalyticsJobsConfig()


def test_analytics_wait_points_are_off_without_the_test_variable(environment) -> None:
    environment({})

    wait_points = AnalyticsJobsConfig().analytics().settings().wait_points

    assert wait_points.enabled is False
    assert wait_points.names == frozenset()


def test_analytics_wait_points_read_the_named_points(environment, tmp_path) -> None:
    environment(
        {
            "ANALYTICS_TEST_WAIT_POINTS": "after_claim, before_save_commit",
            "ANALYTICS_TEST_WAIT_DIRECTORY": str(tmp_path),
        }
    )

    wait_points = AnalyticsJobsConfig().analytics().settings().wait_points

    assert wait_points.names == {"after_claim", "before_save_commit"}
    assert wait_points.directory == tmp_path


def test_analytics_wait_points_reject_unknown_names(environment, tmp_path) -> None:
    environment(
        {
            "ANALYTICS_TEST_WAIT_POINTS": "after_lunch",
            "ANALYTICS_TEST_WAIT_DIRECTORY": str(tmp_path),
        }
    )

    with pytest.raises(ValueError, match="after_lunch"):
        AnalyticsJobsConfig().analytics().settings()


def test_database_settings_require_db_variables(environment) -> None:
    environment(API_ENVIRONMENT)

    with pytest.raises(ValidationError):
        DatabaseSettings()


def test_consumer_config_reads_batch_skipped_topic(environment) -> None:
    environment(BATCH_ENVIRONMENT | {"BATCH_SKIPPED_TOPIC": "test.custom.skipped"})

    assert ConsumerConfig().batch_delivery.skipped_topic == "test.custom.skipped"


def test_consumer_config_defaults_batch_skipped_topic(environment) -> None:
    environment(BATCH_ENVIRONMENT)

    assert (
        ConsumerConfig().batch_delivery.skipped_topic
        == "activities.registration-requested.skipped"
    )


def test_consumer_config_rejects_empty_batch_skipped_topic(environment) -> None:
    environment(BATCH_ENVIRONMENT | {"BATCH_SKIPPED_TOPIC": ""})

    with pytest.raises(ValidationError):
        ConsumerConfig()


@pytest.mark.parametrize("enabled", [True, False])
def test_batch_delivery_rejects_the_same_topic_and_skipped_topic(enabled) -> None:
    with pytest.raises(ValidationError):
        BatchDeliveryConfig(enabled=enabled, topic="same", skipped_topic="same")


def test_consumer_config_rejects_the_same_batch_topics(environment) -> None:
    environment(BATCH_ENVIRONMENT | {"BATCH_SKIPPED_TOPIC": "test.custom.activities"})

    with pytest.raises(ValidationError):
        ConsumerConfig()


def test_consumer_config_rejects_batch_topic_equal_to_the_default_skipped_topic(
    environment,
) -> None:
    environment(
        BATCH_ENVIRONMENT | {"BATCH_TOPIC": "activities.registration-requested.skipped"}
    )

    with pytest.raises(ValidationError):
        ConsumerConfig()


def test_api_config_rejects_the_same_batch_topics(environment) -> None:
    environment(
        API_ENVIRONMENT
        | BATCH_ENVIRONMENT
        | {"BATCH_SKIPPED_TOPIC": "test.custom.activities"}
    )

    with pytest.raises(ValidationError):
        ApiConfig()


def test_batch_topic_rejects_empty_value() -> None:
    with pytest.raises(ValidationError):
        BatchDeliveryConfig(topic="")


@pytest.mark.parametrize("field", ["bootstrap_servers", "group_id"])
def test_batch_connection_settings_reject_empty_values(field):
    with pytest.raises(ValidationError):
        BatchDeliveryConfig(**{field: ""})


def test_auth_settings_reject_short_jwt_secret() -> None:
    with pytest.raises(ValidationError):
        AuthSettings(
            jwt_secret_key="short",
            macos_callback_uri="com.example.mosemo:/auth/callback",
        )


@pytest.mark.parametrize(
    "callback_uri",
    [
        "https://example.com/auth/callback",
        "mosemo:/auth/callback",
        "com.example.mosemo://auth/callback",
        "com.example.mosemo:/auth/callback?next=other",
    ],
)
def test_auth_settings_reject_invalid_callback_uri(callback_uri: str) -> None:
    with pytest.raises(ValidationError):
        AuthSettings(
            jwt_secret_key="test-jwt-secret-key-that-is-at-least-32-bytes",
            macos_callback_uri=callback_uri,
        )


@pytest.mark.parametrize(
    ("app_env", "secure_cookies"), [("prod", True), ("test", False), ("local", False)]
)
def test_identity_config_uses_secure_cookies_only_in_prod(
    api_config: ApiConfig, app_env: str, *, secure_cookies: bool
) -> None:
    config = api_config.model_copy(update={"app_env": app_env}).identity()

    assert config.secure_cookies is secure_cookies


def test_identity_config_carries_api_values(api_config: ApiConfig) -> None:
    assert api_config.identity() == IdentityConfig(
        kakao_rest_api_key="test-rest-api-key",
        kakao_client_secret="test-client-secret",
        kakao_redirect_uri="http://localhost:8000/api/v1/auth/kakao/callback",
        jwt_secret_key="test-jwt-secret-key-that-is-at-least-32-bytes",
        jwt_issuer="mosemo",
        jwt_audience="mosemo-api",
        access_token_ttl_seconds=900,
        refresh_token_ttl_seconds=2_592_000,
        authorization_code_ttl_seconds=60,
        macos_callback_uri="com.example.mosemo:/auth/callback",
        secure_cookies=False,
    )


def test_identity_config_repr_hides_secrets(identity_config: IdentityConfig) -> None:
    assert "test-client-secret" not in repr(identity_config)
    assert "test-jwt-secret-key" not in repr(identity_config)
    assert "test-rest-api-key" in repr(identity_config)


@pytest.mark.parametrize("model", [None, "", "gpt-5", "openai:", ":gpt-5"])
def test_api_config_rejects_a_missing_agent_model_or_one_without_a_provider(
    environment, model: str | None
) -> None:
    values = {k: v for k, v in API_ENVIRONMENT.items() if k != "AGENT_MODEL"}
    environment(values if model is None else values | {"AGENT_MODEL": model})

    with pytest.raises(ValidationError):
        ApiConfig()


@pytest.mark.parametrize("app_env", ["test", "local", "openapi"])
def test_the_test_agent_model_is_accepted_outside_production(
    environment, app_env: str
) -> None:
    environment(API_ENVIRONMENT | {"MOSEMO_ENV": app_env, "AGENT_MODEL": "test"})

    assert ApiConfig().agent_config().model == "test"


def test_the_test_agent_model_is_refused_in_production(environment) -> None:
    environment(API_ENVIRONMENT | {"AGENT_MODEL": "test"})

    with pytest.raises(ValidationError, match="prod"):
        ApiConfig()


def test_agent_settings_default_to_the_plan_values(environment) -> None:
    environment(API_ENVIRONMENT)

    config = ApiConfig().agent_config()

    assert config == AgentConfig(
        model="openai:fake-model",
        model_effort=None,
        questions_enabled=True,
        answer_timeout_seconds=45,
        model_request_limit=8,
        query_limit=12,
    )
    assert config.question_settings() == QuestionSettings(
        questions_enabled=True, answer_timeout=timedelta(seconds=45)
    )


def test_agent_settings_read_their_variables(environment) -> None:
    environment(
        API_ENVIRONMENT
        | {
            "AGENT_MODEL": "google:gemini-3.1-flash-lite",
            "AGENT_MODEL_EFFORT": "high",
            "AGENT_QUESTIONS_ENABLED": "false",
            "AGENT_ANSWER_TIMEOUT_SECONDS": "30",
            "AGENT_MODEL_REQUEST_LIMIT": "4",
            "AGENT_QUERY_LIMIT": "6",
        }
    )

    config = ApiConfig().agent_config()

    assert config == AgentConfig(
        model="google:gemini-3.1-flash-lite",
        model_effort="high",
        questions_enabled=False,
        answer_timeout_seconds=30,
        model_request_limit=4,
        query_limit=6,
    )
    assert config.question_settings().acceptance_expiry == timedelta(seconds=60)
    answer_model = config.answer_model()
    assert isinstance(answer_model, PydanticAIAnswerModel)
    assert answer_model._effort == "high"


@pytest.mark.parametrize(
    "variable",
    ["AGENT_ANSWER_TIMEOUT_SECONDS", "AGENT_MODEL_REQUEST_LIMIT", "AGENT_QUERY_LIMIT"],
)
def test_agent_limits_must_be_positive(environment, variable: str) -> None:
    environment(API_ENVIRONMENT | {variable: "0"})

    with pytest.raises(ValidationError):
        ApiConfig()


@pytest.mark.parametrize("effort", ["", "none", "max", "xhigh", "HIGH", "1"])
def test_agent_model_effort_must_be_low_medium_or_high(
    environment, effort: str
) -> None:
    """AC-9309."""
    environment(API_ENVIRONMENT | {"AGENT_MODEL_EFFORT": effort})

    with pytest.raises(ValidationError):
        ApiConfig()


def test_api_config_errors_do_not_show_the_redis_url(environment) -> None:
    """A whole-model check failure must not print the raw input (#537)."""
    environment(API_ENVIRONMENT | {"AGENT_MODEL": "test"})

    with pytest.raises(ValidationError) as raised:
        ApiConfig()

    assert "redis-password" not in str(raised.value)


OUTAGE_START = "2026-12-20T00:00:00+09:00"
OUTAGE_END = "2026-12-23T00:00:00+09:00"


@pytest.mark.parametrize(
    "values",
    [{}, {"OUTAGE_START": "", "OUTAGE_END": ""}],
    ids=["unset", "empty"],
)
def test_api_config_has_no_outage_period_by_default(environment, values) -> None:
    environment(API_ENVIRONMENT | values)

    assert ApiConfig().outage.period() is None


@pytest.mark.parametrize(
    ("start", "end"),
    [(OUTAGE_START, OUTAGE_END), (OUTAGE_START, OUTAGE_START)],
    ids=["period", "single-instant"],
)
def test_api_config_reads_the_outage_period(environment, start, end) -> None:
    environment(API_ENVIRONMENT | {"OUTAGE_START": start, "OUTAGE_END": end})

    period = ApiConfig().outage.period()

    assert period is not None
    assert period.start == datetime.fromisoformat(start)
    assert period.end == datetime.fromisoformat(end)


@pytest.mark.parametrize(
    "values",
    [
        {"OUTAGE_START": OUTAGE_START},
        {"OUTAGE_END": OUTAGE_END},
        {"OUTAGE_START": OUTAGE_START, "OUTAGE_END": ""},
        {"OUTAGE_START": "", "OUTAGE_END": OUTAGE_END},
        {"OUTAGE_START": "2026-12-20T00:00:00", "OUTAGE_END": OUTAGE_END},
        {"OUTAGE_START": OUTAGE_START, "OUTAGE_END": "2026-12-23T00:00:00"},
        {"OUTAGE_START": "yesterday", "OUTAGE_END": OUTAGE_END},
        {"OUTAGE_START": "20261220", "OUTAGE_END": OUTAGE_END},
        {"OUTAGE_START": OUTAGE_START, "OUTAGE_END": "1797951600"},
        {"OUTAGE_START": OUTAGE_END, "OUTAGE_END": OUTAGE_START},
    ],
    ids=[
        "start-only",
        "end-only",
        "empty-end",
        "empty-start",
        "start-without-zone",
        "end-without-zone",
        "not-a-time",
        "date-number",
        "timestamp-number",
        "start-after-end",
    ],
)
def test_api_config_rejects_an_invalid_outage_period(environment, values) -> None:
    environment(API_ENVIRONMENT | values)

    with pytest.raises(ValidationError, match="OUTAGE"):
        ApiConfig()

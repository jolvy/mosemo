"""Settings that the API process reads and validates at startup."""

from datetime import datetime
from functools import cache
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from mosemo.agent import bootstrap as agent_bootstrap
from mosemo.agent.bootstrap import AgentConfig, ModelEffort
from mosemo.identity.bootstrap import IdentityConfig
from mosemo.observation.bootstrap import OutagePeriod
from mosemo.platform.messaging.config import BatchDeliveryConfig

_MIN_JWT_SECRET_KEY_BYTES = 32


class KakaoSettings(BaseModel):
    rest_api_key: str = Field(validation_alias="REST_API_KEY")
    client_secret: SecretStr = Field(validation_alias="CLIENT_SECRET")
    redirect_uri: str = Field(validation_alias="REDIRECT_URI")


class AuthSettings(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    jwt_secret_key: SecretStr = Field(validation_alias="JWT_SECRET_KEY")
    jwt_issuer: str = Field(default="mosemo", validation_alias="JWT_ISSUER")
    jwt_audience: str = Field(
        default="mosemo-api",
        validation_alias="JWT_AUDIENCE",
    )
    access_token_ttl_seconds: int = Field(
        default=900,
        gt=0,
        validation_alias="ACCESS_TOKEN_TTL_SECONDS",
    )
    refresh_token_ttl_seconds: int = Field(
        default=2_592_000,
        gt=0,
        validation_alias="REFRESH_TOKEN_TTL_SECONDS",
    )
    authorization_code_ttl_seconds: int = Field(
        default=60,
        gt=0,
        validation_alias="AUTHORIZATION_CODE_TTL_SECONDS",
    )
    macos_callback_uri: str = Field(validation_alias="MACOS_CALLBACK_URI")

    @field_validator("jwt_secret_key")
    @classmethod
    def validate_jwt_secret_key(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value().encode()) < _MIN_JWT_SECRET_KEY_BYTES:
            raise ValueError("JWT secret key must be at least 32 bytes")
        return value

    @field_validator("macos_callback_uri")
    @classmethod
    def validate_macos_callback_uri(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            not parsed.scheme
            or parsed.scheme in {"http", "https"}
            or "." not in parsed.scheme
            or parsed.netloc
            or not parsed.path.startswith("/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "macOS callback URI must use a reverse-domain custom scheme "
                "without authority, query, or fragment"
            )
        return value


class AgentSettings(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    model: str = Field(validation_alias="MODEL")
    model_effort: ModelEffort | None = Field(
        default=None, validation_alias="MODEL_EFFORT"
    )
    questions_enabled: bool = Field(default=True, validation_alias="QUESTIONS_ENABLED")
    answer_timeout_seconds: float = Field(
        default=45, gt=0, validation_alias="ANSWER_TIMEOUT_SECONDS"
    )
    model_request_limit: int = Field(
        default=8, gt=0, validation_alias="MODEL_REQUEST_LIMIT"
    )
    query_limit: int = Field(default=12, gt=0, validation_alias="QUERY_LIMIT")

    @field_validator("model")
    @classmethod
    def validate_model(cls, value: str) -> str:
        if value == agent_bootstrap.TEST_MODEL:
            return value
        provider, _, name = value.partition(":")
        if not provider or not name:
            raise ValueError("AGENT_MODEL must be provider:model, e.g. openai:gpt-5")
        return value


def _outage_time(value: str) -> datetime:
    # Pydantic would read a number such as `20261220` as a time in 1970.
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"{value} has no time zone")
    return parsed


class OutageSettings(BaseModel):
    """The one server outage whose records are accepted after 24 hours."""

    model_config = ConfigDict(populate_by_name=True)

    start: str = Field(default="", validation_alias="START")
    end: str = Field(default="", validation_alias="END")

    @model_validator(mode="after")
    def reject_an_invalid_period(self) -> OutageSettings:
        self.period()
        return self

    def period(self) -> OutagePeriod | None:
        """`None` while both values are unset or empty."""
        if not self.start and not self.end:
            return None
        if not self.start or not self.end:
            raise ValueError("OUTAGE_START and OUTAGE_END must be set together")
        try:
            return OutagePeriod(
                start=_outage_time(self.start), end=_outage_time(self.end)
            )
        except ValueError as error:
            # The startup log is where an operator looks for the variable names.
            raise ValueError(f"OUTAGE_START or OUTAGE_END: {error}") from error


class ApiConfig(BaseSettings):
    app_env: str = Field(validation_alias="MOSEMO_ENV")
    kakao: KakaoSettings = Field(validation_alias="KAKAO")
    auth: AuthSettings = Field(validation_alias="AUTH")
    agent: AgentSettings = Field(validation_alias="AGENT")
    batch_delivery: BatchDeliveryConfig = Field(
        default_factory=BatchDeliveryConfig, validation_alias="BATCH"
    )
    outage: OutageSettings = Field(
        default_factory=OutageSettings, validation_alias="OUTAGE"
    )
    # Login sessions and authorization codes (ADR 0020); not connected at startup.
    redis_url: SecretStr = Field(min_length=1, validation_alias="REDIS_URL")

    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        env_nested_delimiter="_",
        env_nested_max_split=1,
        populate_by_name=True,
        # A whole-model check would otherwise show the raw input, secrets included.
        hide_input_in_errors=True,
    )

    @model_validator(mode="after")
    def reject_the_test_model_in_production(self) -> ApiConfig:
        if self.app_env == "prod" and self.agent.model == agent_bootstrap.TEST_MODEL:
            raise ValueError("AGENT_MODEL test is not allowed when MOSEMO_ENV is prod")
        return self

    def agent_config(self) -> AgentConfig:
        agent = self.agent
        return AgentConfig(
            model=agent.model,
            model_effort=agent.model_effort,
            questions_enabled=agent.questions_enabled,
            answer_timeout_seconds=agent.answer_timeout_seconds,
            model_request_limit=agent.model_request_limit,
            query_limit=agent.query_limit,
        )

    def identity(self) -> IdentityConfig:
        return IdentityConfig(
            kakao_rest_api_key=self.kakao.rest_api_key,
            kakao_client_secret=self.kakao.client_secret.get_secret_value(),
            kakao_redirect_uri=self.kakao.redirect_uri,
            jwt_secret_key=self.auth.jwt_secret_key.get_secret_value(),
            jwt_issuer=self.auth.jwt_issuer,
            jwt_audience=self.auth.jwt_audience,
            access_token_ttl_seconds=self.auth.access_token_ttl_seconds,
            refresh_token_ttl_seconds=self.auth.refresh_token_ttl_seconds,
            authorization_code_ttl_seconds=self.auth.authorization_code_ttl_seconds,
            macos_callback_uri=self.auth.macos_callback_uri,
            secure_cookies=self.app_env == "prod",
        )


@cache
def get_api_config() -> ApiConfig:
    return ApiConfig()

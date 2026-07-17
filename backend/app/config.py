from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Environment-only configuration for the API-only daily verifier."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="",
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,
    )

    environment: str = Field(
        default="development", validation_alias=AliasChoices("APP_ENV", "ENVIRONMENT")
    )
    public_api_base_url: str = "http://localhost:8000"
    ops_api_base_url: str = "http://localhost:8001"

    database_url: SecretStr = SecretStr(
        "postgresql+asyncpg://onlinemini:onlinemini@localhost:5432/onlinemini"
    )
    database_pool_size: int = Field(default=20, ge=1, le=200)
    database_max_overflow: int = Field(default=20, ge=0, le=200)
    database_pool_timeout_seconds: int = Field(default=30, ge=1, le=300)
    database_statement_timeout_ms: int = Field(default=30_000, ge=1_000)
    database_echo: bool = False
    redis_url: SecretStr = SecretStr("redis://localhost:6379/0")
    celery_broker_url: SecretStr = SecretStr("redis://localhost:6379/1")
    celery_result_backend: SecretStr = SecretStr("redis://localhost:6379/2")

    observation_retention_days: int = Field(default=180, ge=1)
    business_retention_days: int = Field(default=1095, ge=1)

    # A legacy single-account form remains readable so an existing deployment can
    # migrate without exposing its password. New accounts belong in the JSON pool.
    chanmama_username: str = ""
    chanmama_password: SecretStr = SecretStr("")
    chanmama_account_id: str = ""
    chanmama_accounts_json: SecretStr = SecretStr("")
    chanmama_probe_timeout_seconds: int = Field(
        default=30,
        ge=1,
        le=120,
        validation_alias=AliasChoices(
            "CHANMAMA_REQUEST_TIMEOUT_SECONDS", "CHANMAMA_PROBE_TIMEOUT_SECONDS"
        ),
    )
    chanmama_max_accounts_per_probe: int = Field(default=8, ge=1, le=64)
    chanmama_auth_cooldown_seconds: int = Field(default=300, ge=30, le=3600)
    chanmama_rate_limit_cooldown_seconds: int = Field(default=120, ge=10, le=3600)
    chanmama_transient_cooldown_seconds: int = Field(default=30, ge=5, le=600)
    chanmama_account_default_max_qps: float = Field(default=2.0, gt=0, le=100)
    chanmama_account_default_max_concurrency: int = Field(default=2, ge=1, le=100)

    chanmama_history_calls_enabled: bool = False
    chanmama_history_timeout_seconds: int = Field(default=30, ge=1, le=120)
    chanmama_history_page_size: int = Field(default=50, ge=1, le=100)
    chanmama_history_max_pages: int = Field(default=100, ge=1, le=1000)
    chanmama_history_scan_max_attempts: int = Field(default=5, ge=1, le=20)
    chanmama_history_retry_base_seconds: int = Field(default=60, ge=10, le=3600)
    chanmama_history_lease_seconds: int = Field(default=180, ge=60, le=3600)
    chanmama_history_lease_recovery_interval_seconds: int = Field(default=30, ge=10, le=300)

    daily_history_refresh_interval_minutes: int = Field(default=60, ge=5, le=1440)
    daily_history_poll_hour_beijing: int = Field(default=9, ge=0, le=23)
    daily_history_poll_minute_beijing: int = Field(default=0, ge=0, le=59)
    daily_history_settlement_deadline_hours: int = Field(default=48, ge=1, le=720)

    external_cooperation_enabled: bool = False
    external_cooperation_app_id: str = ""
    external_cooperation_app_secret: SecretStr = SecretStr("")
    external_cooperation_previous_app_secret: SecretStr = SecretStr("")
    external_hmac_max_skew_seconds: int = Field(default=300, ge=30, le=900)
    external_hmac_nonce_ttl_seconds: int = Field(default=600, ge=300, le=3600)
    external_callback_allowed_hosts: str = ""
    # Plain HTTP is an explicit non-production compatibility escape hatch. It
    # remains constrained by the callback host/port allowlist and SSRF checks.
    external_callback_allow_http: bool = False
    external_callback_timeout_seconds: int = Field(default=15, ge=1, le=120)
    external_callback_lease_seconds: int = Field(default=120, ge=30, le=900)
    external_callback_retry_schedule_seconds: str = "30,120,600,1800,7200,21600,86400"

    # Initial credential provisioning is an explicit one-shot management command,
    # never an automatic startup side effect.
    bootstrap_ops_credential_name: str = "liangtao-ops"
    bootstrap_ops_credential_secret: SecretStr = SecretStr("")
    bootstrap_ops_credential_scopes: str = "*"

    @field_validator("environment", mode="before")
    @classmethod
    def normalize_environment(cls, value: object) -> str:
        normalized = str(value).strip().casefold()
        aliases = {"dev": "development", "prod": "production"}
        normalized = aliases.get(normalized, normalized)
        if normalized not in {"development", "test", "staging", "production"}:
            raise ValueError(
                "APP_ENV must be development, test, staging, or production"
            )
        return normalized

    @property
    def external_callback_host_allowlist(self) -> frozenset[str]:
        return frozenset(
            value.strip().casefold()
            for value in self.external_callback_allowed_hosts.split(",")
            if value.strip()
        )

    @property
    def external_callback_retry_schedule(self) -> tuple[int, ...]:
        try:
            values = tuple(
                int(value.strip())
                for value in self.external_callback_retry_schedule_seconds.split(",")
                if value.strip()
            )
        except ValueError as exc:
            raise ValueError(
                "EXTERNAL_CALLBACK_RETRY_SCHEDULE_SECONDS must be comma-separated integers"
            ) from exc
        if not values or any(value <= 0 for value in values) or tuple(sorted(values)) != values:
            raise ValueError(
                "EXTERNAL_CALLBACK_RETRY_SCHEDULE_SECONDS must be positive and ascending"
            )
        return values

    @property
    def bootstrap_ops_scopes(self) -> tuple[str, ...]:
        return tuple(
            value.strip()
            for value in self.bootstrap_ops_credential_scopes.split(",")
            if value.strip()
        )

    def _account_value(self, item: dict[str, Any], camel: str, snake: str) -> Any:
        return item[camel] if camel in item else item.get(snake)

    def _validate_chanmama_accounts(self) -> None:
        encoded = self.chanmama_accounts_json.get_secret_value().strip()
        if not encoded:
            # Zero accounts is an observable provider state, not a process-readiness failure.
            return
        try:
            payload = json.loads(encoded)
        except json.JSONDecodeError as exc:
            raise ValueError("CHANMAMA_ACCOUNTS_JSON must be valid JSON") from exc
        if not isinstance(payload, list):
            raise ValueError("CHANMAMA_ACCOUNTS_JSON must be a JSON array")
        account_ids: set[str] = set()
        for item in payload:
            if not isinstance(item, dict):
                raise ValueError("each Chanmama account must be a JSON object")
            account_id = self._account_value(item, "accountId", "account_id")
            if not isinstance(account_id, str) or not account_id.strip():
                raise ValueError("each Chanmama account requires accountId")
            normalized_id = account_id.strip()
            if normalized_id in account_ids:
                raise ValueError("Chanmama accountId values must be unique")
            account_ids.add(normalized_id)
            enabled = item.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ValueError("Chanmama account enabled must be boolean")
            username = item.get("username")
            password = item.get("password")
            if enabled and (not isinstance(username, str) or not username.strip()):
                raise ValueError("each enabled Chanmama account requires username")
            if enabled and (not isinstance(password, str) or not password):
                raise ValueError("each enabled Chanmama account requires password")
            version = self._account_value(item, "credentialVersion", "credential_version")
            if version is not None and (
                isinstance(version, bool)
                or not isinstance(version, int)
                or version < 1
            ):
                raise ValueError("credentialVersion must be a positive integer")
            max_qps = self._account_value(item, "maxQps", "max_qps")
            if max_qps is not None and (
                isinstance(max_qps, bool) or not isinstance(max_qps, (int, float)) or max_qps <= 0
            ):
                raise ValueError("maxQps must be positive")
            concurrency = self._account_value(item, "maxConcurrency", "max_concurrency")
            if concurrency is not None and (
                isinstance(concurrency, bool) or not isinstance(concurrency, int) or concurrency < 1
            ):
                raise ValueError("maxConcurrency must be a positive integer")

    @model_validator(mode="after")
    def validate_deployment(self) -> Settings:
        if not self.database_url.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must use postgresql+asyncpg")
        self._validate_chanmama_accounts()
        _ = self.external_callback_retry_schedule
        if self.external_cooperation_enabled:
            current = self.external_cooperation_app_secret.get_secret_value()
            previous = self.external_cooperation_previous_app_secret.get_secret_value()
            if not self.external_cooperation_app_id.strip():
                raise ValueError("EXTERNAL_COOPERATION_APP_ID is required")
            if len(current) < 32:
                raise ValueError("EXTERNAL_COOPERATION_APP_SECRET must be at least 32 characters")
            if previous and (len(previous) < 32 or previous == current):
                raise ValueError(
                    "EXTERNAL_COOPERATION_PREVIOUS_APP_SECRET must be distinct "
                    "and at least 32 characters"
                )
            if not self.external_callback_host_allowlist:
                raise ValueError("EXTERNAL_CALLBACK_ALLOWED_HOSTS is required")
        if self.environment == "production":
            if "onlinemini:onlinemini@" in self.database_url.get_secret_value().casefold():
                raise ValueError("default database credentials are forbidden in production")
            if not self.public_api_base_url.startswith("https://"):
                raise ValueError("PUBLIC_API_BASE_URL must use HTTPS in production")
            if not self.ops_api_base_url.startswith("https://"):
                raise ValueError("OPS_API_BASE_URL must use HTTPS in production")
            if self.external_callback_allow_http:
                raise ValueError("EXTERNAL_CALLBACK_ALLOW_HTTP is forbidden in production")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

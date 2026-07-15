from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from app.enums import (
    AdjudicationDecision,
    DataQuality,
    ExternalCallbackAttemptOutcome,
    ExternalCallbackAttemptTrigger,
    ExternalCallbackStatus,
    ExternalCooperationStatus,
    ExternalResult,
    HistoryConsumerStatus,
    HistoryScanScope,
    HistoryScanStatus,
)
from app.schemas.common import ApiModel, Reason, require_aware

OPS_SCOPES = frozenset(
    {
        "ops:read",
        "ops:history:retry",
        "ops:callbacks:replay",
        "ops:adjudicate",
        "ops:credentials:manage",
    }
)


class OpsOverview(ApiModel):
    tasks_total: int
    tasks_verifying: int
    tasks_terminal: int
    scans_pending: int
    scans_running: int
    scans_incomplete: int
    callbacks_pending: int
    callbacks_dead: int
    measured_at: datetime


class OpsTaskView(ApiModel):
    id: str
    app_id: str
    external_activity_id: str
    cooperation_id: str
    kol_id: str
    douyin_account: str
    goods_id: str
    verification_start_date: date
    verification_end_date: date
    status: ExternalCooperationStatus
    data_quality: DataQuality | None = None
    result: ExternalResult | None = None
    result_version: int
    activity_id: str
    activity_member_id: str | None = None
    claimed_at: datetime
    last_result_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class OpsTaskList(ApiModel):
    items: list[OpsTaskView]
    total: int


class OpsScanConsumerView(ApiModel):
    id: str
    activity_id: str
    activity_member_id: str
    target_product_id: str
    status: HistoryConsumerStatus
    matched_observation_id: str | None = None
    reason: str | None = None


class OpsScanView(ApiModel):
    id: str
    influencer_id: str
    douyin_account: str
    scope: HistoryScanScope
    status: HistoryScanStatus
    query_start_date: date
    query_end_date: date
    account_id: str | None = None
    expected_pages: int | None = None
    pages_fetched: int
    records_fetched: int
    complete_attempt_count: int
    is_complete: bool
    attempt_count: int
    available_at: datetime
    lease_generation: int
    lease_expires_at: datetime | None = None
    termination_reason: str | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    captured_at: datetime | None = None
    finished_at: datetime | None = None
    consumers: list[OpsScanConsumerView] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class OpsScanList(ApiModel):
    items: list[OpsScanView]
    total: int


class OpsScanPageView(ApiModel):
    id: str
    attempt_generation: int
    page_number: int
    record_count: int
    reported_total_pages: int
    response_sha256: str
    captured_at: datetime


class OpsProductView(ApiModel):
    id: str
    page_id: str
    product_id: str
    title: str | None = None
    product_url: str | None = None
    image_url: str | None = None
    shop_id: str | None = None
    shop_name: str | None = None
    temporal_precision: str
    data_quality: DataQuality
    captured_at: datetime


class OpsScanDetail(OpsScanView):
    pages: list[OpsScanPageView]
    products: list[OpsProductView]


class OpsReasonRequest(ApiModel):
    reason: Reason


class OpsCallbackAttemptView(ApiModel):
    id: str
    attempt_number: int
    trigger: ExternalCallbackAttemptTrigger
    outcome: ExternalCallbackAttemptOutcome | None = None
    http_status: int | None = None
    error_type: str | None = None
    error_message: str | None = None
    duration_ms: int | None = None
    started_at: datetime
    finished_at: datetime | None = None


class OpsCallbackView(ApiModel):
    id: str
    cooperation_task_id: str
    result_id: str
    event_id: str
    result_version: int
    status: ExternalCallbackStatus
    callback_host: str
    attempt_count: int
    cycle_attempt_count: int
    max_attempts: int
    next_attempt_at: datetime
    last_attempt_at: datetime | None = None
    last_http_status: int | None = None
    last_error_type: str | None = None
    last_error: str | None = None
    delivered_at: datetime | None = None
    dead_at: datetime | None = None
    manual_replay_count: int
    created_at: datetime
    updated_at: datetime


class OpsCallbackDetail(OpsCallbackView):
    payload: dict[str, Any]
    attempts: list[OpsCallbackAttemptView]


class OpsCallbackList(ApiModel):
    items: list[OpsCallbackView]
    total: int


class ChanmamaAccountHealth(ApiModel):
    account_id: str
    enabled: bool
    credential_version: str
    status: Literal["HEALTHY", "COOLDOWN", "AUTH_BLOCKED", "UNKNOWN"]
    cooldown_reason: str | None = None
    cooldown_seconds_remaining: int | None = None
    max_qps: float
    max_concurrency: int
    auth_error_count: int = 0
    auth_blocked_count: int = 0
    rate_limited_count: int = 0
    transient_error_count: int = 0
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    health_store_error: bool = False


class ChanmamaAccountHealthList(ApiModel):
    items: list[ChanmamaAccountHealth]
    total: int


CredentialStatus = Literal["ACTIVE", "EXPIRED", "REVOKED"]


class OpsCredentialCreate(ApiModel):
    name: str = Field(min_length=1, max_length=128)
    scopes: list[str] = Field(min_length=1, max_length=len(OPS_SCOPES))
    expires_at: datetime | None = None
    reason: Reason

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("credential name cannot be blank")
        return value

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, value: list[str]) -> list[str]:
        normalized = sorted({item.strip() for item in value})
        if len(normalized) != len(value) or not set(normalized) <= OPS_SCOPES:
            raise ValueError("scopes must be unique supported operations scopes")
        return normalized

    @field_validator("expires_at")
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        return require_aware(value) if value is not None else None

    @model_validator(mode="after")
    def valid_expiry(self) -> OpsCredentialCreate:
        if self.expires_at is not None:
            from app.services.events import now_utc

            if self.expires_at <= now_utc():
                raise ValueError("credential expiry must be in the future")
            if self.expires_at - now_utc() > timedelta(days=365):
                raise ValueError("credential expiry cannot exceed 365 days")
        return self


class OpsCredentialView(ApiModel):
    id: str
    name: str
    key_prefix: str
    scopes: list[str]
    status: CredentialStatus
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    revoked_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class OpsCredentialIssued(OpsCredentialView):
    api_token: str | None
    token_returned: bool
    message: str


class OpsCredentialList(ApiModel):
    items: list[OpsCredentialView]
    total: int


class OpsAdjudicationCreate(ApiModel):
    decision: AdjudicationDecision
    reason: Reason


class OpsAdjudicationView(ApiModel):
    id: str
    activity_id: str
    activity_member_id: str
    decision: AdjudicationDecision
    reason: str
    created_at: datetime

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import (
    ConfigDict,
    Field,
    StrictStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.enums import (
    DataQuality,
    ExternalCallbackStatus,
    ExternalCooperationStatus,
    ExternalInboundEventStatus,
    ExternalInboundEventType,
    ExternalResult,
    ExternalResultEventType,
)
from app.schemas.common import ApiModel, Reason, require_aware

ExternalIdentifier = Annotated[
    StrictStr,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=255),
]
ExternalAppId = Annotated[
    StrictStr,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
]
ExternalProductId = Annotated[
    StrictStr,
    StringConstraints(pattern=r"^[0-9]+$", min_length=1, max_length=64),
]
ExternalDouyinAccount = Annotated[
    StrictStr,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
]
ExternalCallbackUrl = Annotated[
    StrictStr,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2048),
]


def _to_camel(value: str) -> str:
    first, *rest = value.split("_")
    return first + "".join(part.capitalize() for part in rest)


class ExternalApiModel(ApiModel):
    model_config = ConfigDict(
        from_attributes=True,
        extra="forbid",
        populate_by_name=True,
        alias_generator=_to_camel,
    )


class ExternalEventBase(ExternalApiModel):
    event_id: ExternalIdentifier
    event_type: ExternalInboundEventType
    external_activity_id: ExternalIdentifier


class ExternalClaimedEvent(ExternalEventBase):
    event_type: Literal[ExternalInboundEventType.CLAIMED]
    cooperation_id: ExternalIdentifier
    kol_id: ExternalIdentifier
    douyin_account: ExternalDouyinAccount
    goods_id: ExternalProductId
    verification_start_date: date
    verification_end_date: date
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"
    claimed_at: datetime
    callback_url: ExternalCallbackUrl
    listen_duration_days: int | None = Field(default=None, ge=1, le=3650)

    @field_validator("claimed_at")
    @classmethod
    def claimed_at_must_be_aware(cls, value: datetime) -> datetime:
        return require_aware(value)

    @field_validator("callback_url")
    @classmethod
    def callback_must_use_https(cls, value: str) -> str:
        if not value.lower().startswith("https://"):
            raise ValueError("callbackUrl must use HTTPS")
        return value

    @model_validator(mode="after")
    def valid_verification_window(self) -> ExternalClaimedEvent:
        if self.verification_end_date < self.verification_start_date:
            raise ValueError("verificationEndDate must not be before verificationStartDate")
        return self


class ExternalCancelledEvent(ExternalEventBase):
    event_type: Literal[ExternalInboundEventType.CANCELLED]
    cooperation_id: ExternalIdentifier
    kol_id: ExternalIdentifier
    cancelled_at: datetime
    reason: Reason

    @field_validator("cancelled_at")
    @classmethod
    def cancelled_at_must_be_aware(cls, value: datetime) -> datetime:
        return require_aware(value)


class ExternalWindowExtendedEvent(ExternalEventBase):
    event_type: Literal[ExternalInboundEventType.WINDOW_EXTENDED]
    verification_end_date: date
    extended_at: datetime
    reason: Reason

    @field_validator("extended_at")
    @classmethod
    def extended_at_must_be_aware(cls, value: datetime) -> datetime:
        return require_aware(value)


ExternalCooperationEvent = Annotated[
    ExternalClaimedEvent | ExternalCancelledEvent | ExternalWindowExtendedEvent,
    Field(discriminator="event_type"),
]


class ExternalEventReceipt(ExternalApiModel):
    receipt_id: str
    event_id: str
    event_type: ExternalInboundEventType
    status: ExternalInboundEventStatus
    cooperation_task_id: str | None = None
    accepted_at: datetime


class ExternalCooperationTaskView(ExternalApiModel):
    id: str
    app_id: str
    external_activity_id: str
    cooperation_id: str
    kol_id: str
    douyin_account: str
    goods_id: str
    verification_start_date: date
    verification_end_date: date
    timezone: str
    claimed_at: datetime
    status: ExternalCooperationStatus
    current_result_version: int
    activity_id: str
    activity_member_id: str | None = None
    cancelled_at: datetime | None = None
    cancellation_reason: str | None = None
    last_result_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ExternalResultPayload(ExternalApiModel):
    event_id: str
    event_type: ExternalResultEventType
    result_version: int = Field(ge=1)
    external_activity_id: str
    cooperation_id: str
    kol_id: str
    goods_id: str
    result: ExternalResult
    verification_start_date: date
    verification_end_date: date
    evidence_date: date | None = None
    verified_at: datetime
    evidence_source: str
    data_quality: DataQuality
    reason_code: str


class ExternalCooperationResultView(ExternalResultPayload):
    id: str
    cooperation_task_id: str
    created_at: datetime


class ExternalCallbackDeliveryView(ExternalApiModel):
    id: str
    result_id: str
    cooperation_task_id: str
    event_id: str
    status: ExternalCallbackStatus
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


class ExternalCooperationStatusResponse(ExternalApiModel):
    task: ExternalCooperationTaskView
    result: ExternalCooperationResultView | None = None
    delivery: ExternalCallbackDeliveryView | None = None


class ExternalCallbackDeliveryList(ExternalApiModel):
    items: list[ExternalCallbackDeliveryView]
    total: int


class ExternalCallbackAcknowledgement(ExternalApiModel):
    code: int
    message: str | None = None


class ExternalCallbackReplayRequest(ApiModel):
    reason: Reason

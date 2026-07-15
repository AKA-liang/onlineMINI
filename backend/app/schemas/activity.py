from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from app.enums import ActivityStatus, DataQuality, MemberStatus
from app.schemas.common import ApiModel, DouyinId, Reason, StrictProductId, require_aware


class ActivityCreate(ApiModel):
    name: str = Field(min_length=1, max_length=200)
    product_id: StrictProductId
    start_at: datetime
    end_at: datetime

    @field_validator("start_at", "end_at")
    @classmethod
    def timezone_required(cls, value: datetime) -> datetime:
        return require_aware(value)

    @model_validator(mode="after")
    def valid_window(self) -> ActivityCreate:
        if self.start_at >= self.end_at:
            raise ValueError("end_at must be later than start_at")
        return self


class ActivityExtend(ApiModel):
    end_at: datetime
    reason: Reason

    @field_validator("end_at")
    @classmethod
    def timezone_required(cls, value: datetime) -> datetime:
        return require_aware(value)


class ActivityCancel(ApiModel):
    reason: Reason


class ActivityView(ApiModel):
    id: UUID | str
    name: str
    product_id: str
    start_at: datetime
    end_at: datetime
    status: ActivityStatus
    published_at: datetime | None = None
    settling_deadline_at: datetime | None = None
    finished_at: datetime | None = None
    cancelled_at: datetime | None = None
    version: int
    created_at: datetime
    updated_at: datetime
    member_count: int | None = None
    completed_count: int | None = None
    data_quality: str | None = None


class ActivityList(ApiModel):
    items: list[ActivityView]
    total: int


class MemberAddItem(ApiModel):
    douyin_id: DouyinId


class MembersAdd(ApiModel):
    members: list[MemberAddItem] = Field(min_length=1, max_length=5000)

    @model_validator(mode="before")
    @classmethod
    def accept_compact_douyin_ids(cls, value: object) -> object:
        if isinstance(value, dict) and "members" not in value and "douyin_ids" in value:
            return {"members": [{"douyin_id": item} for item in value["douyin_ids"]]}
        return value

    @model_validator(mode="after")
    def unique_members(self) -> MembersAdd:
        ids = [item.douyin_id.casefold() for item in self.members]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate douyin_id in request")
        return self


class MemberCancel(ApiModel):
    reason: Reason


class MemberView(ApiModel):
    id: UUID | str
    activity_id: UUID | str
    influencer_id: UUID | str
    douyin_id: str | None = None
    effective_at: datetime
    status: MemberStatus
    data_quality: DataQuality
    completed_at: datetime | None = None
    cancelled_at: datetime | None = None
    cancellation_reason: str | None = None
    status_reason: str | None = None
    version: int


class MembersAdded(ApiModel):
    created: list[MemberView]
    existing: list[MemberView]
    accepted: int
    duplicates: int
    invalid: list[dict[str, str]] = Field(default_factory=list)


class ActivityDetail(ActivityView):
    members: list[MemberView] = Field(default_factory=list)

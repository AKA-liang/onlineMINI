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
    HistoryScanStatus,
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
    event_id: ExternalIdentifier = Field(
        description="合作方生成的事件唯一编号；用于事件幂等，已使用后不得复用于其他内容。"
    )
    event_type: ExternalInboundEventType = Field(
        description="入站事件类型：CLAIMED（领取）、CANCELLED（取消）或 WINDOW_EXTENDED（延期）。"
    )
    external_activity_id: ExternalIdentifier = Field(
        description="合作方活动编号；用于把同一活动下的达人任务归组，不是 onlineMINI 内部 ID。"
    )


class ExternalClaimedEvent(ExternalEventBase):
    event_type: Literal[ExternalInboundEventType.CLAIMED] = Field(
        description="固定为 CLAIMED，表示达人领取合作任务。"
    )
    cooperation_id: ExternalIdentifier = Field(
        description="合作方合作单编号；与 appId、kolId 共同组成任务唯一业务键。"
    )
    kol_id: ExternalIdentifier = Field(
        description="合作方内部达人编号；仅用于关联和对账，不用于查询蝉妈妈。"
    )
    douyin_account: ExternalDouyinAccount = Field(
        description="达人抖音号；onlineMINI 使用该值在蝉妈妈中严格搜索达人。"
    )
    goods_id: ExternalProductId = Field(
        description="目标商品的抖音原始 product_id；必须以数字字符串传输并精确匹配。"
    )
    verification_start_date: date = Field(
        description="验证开始自然日（含当日），格式 YYYY-MM-DD，按 Asia/Shanghai 解释。"
    )
    verification_end_date: date = Field(
        description="验证结束自然日（含当日），格式 YYYY-MM-DD，按 Asia/Shanghai 解释。"
    )
    timezone: Literal["Asia/Shanghai"] = Field(
        default="Asia/Shanghai",
        description="验证窗口时区；当前固定为 Asia/Shanghai。",
    )
    claimed_at: datetime = Field(
        description="合作方记录的领取时刻，必须带 UTC 偏移；仅用于审计，不替代日期窗口。"
    )
    callback_url: ExternalCallbackUrl = Field(
        description=(
            "接收终态结果的回调地址；默认要求 HTTPS。非生产测试环境可在显式启用后使用"
            "白名单内的 HTTP 主机和端口。"
        )
    )
    listen_duration_days: int | None = Field(
        default=None,
        ge=1,
        le=3650,
        description="旧协议兼容字段；组件接收但不用于计算验证窗口或结算。",
    )

    @field_validator("claimed_at")
    @classmethod
    def claimed_at_must_be_aware(cls, value: datetime) -> datetime:
        return require_aware(value)

    @field_validator("callback_url")
    @classmethod
    def callback_must_use_http_transport(cls, value: str) -> str:
        if not value.lower().startswith(("https://", "http://")):
            raise ValueError("callbackUrl must use HTTP or HTTPS")
        return value

    @model_validator(mode="after")
    def valid_verification_window(self) -> ExternalClaimedEvent:
        if self.verification_end_date < self.verification_start_date:
            raise ValueError("verificationEndDate must not be before verificationStartDate")
        return self


class ExternalCancelledEvent(ExternalEventBase):
    event_type: Literal[ExternalInboundEventType.CANCELLED] = Field(
        description="固定为 CANCELLED，表示取消指定达人合作任务。"
    )
    cooperation_id: ExternalIdentifier = Field(
        description="待取消任务的合作方合作单编号。"
    )
    kol_id: ExternalIdentifier = Field(description="待取消任务的合作方达人编号。")
    cancelled_at: datetime = Field(
        description="合作方记录的取消时刻，必须带 UTC 偏移。"
    )
    reason: Reason = Field(description="取消原因；用于审计，不可为空。")

    @field_validator("cancelled_at")
    @classmethod
    def cancelled_at_must_be_aware(cls, value: datetime) -> datetime:
        return require_aware(value)


class ExternalWindowExtendedEvent(ExternalEventBase):
    event_type: Literal[ExternalInboundEventType.WINDOW_EXTENDED] = Field(
        description="固定为 WINDOW_EXTENDED，表示延长同一活动的验证结束日期。"
    )
    verification_end_date: date = Field(
        description="新的验证结束自然日（含当日）；只能晚于当前结束日期。"
    )
    extended_at: datetime = Field(
        description="合作方记录的延期操作时刻，必须带 UTC 偏移。"
    )
    reason: Reason = Field(description="延期原因；用于审计，不可为空。")

    @field_validator("extended_at")
    @classmethod
    def extended_at_must_be_aware(cls, value: datetime) -> datetime:
        return require_aware(value)


ExternalCooperationEvent = Annotated[
    ExternalClaimedEvent | ExternalCancelledEvent | ExternalWindowExtendedEvent,
    Field(discriminator="event_type"),
]


class ExternalEventReceipt(ExternalApiModel):
    receipt_id: str = Field(description="onlineMINI 生成的入站事件回执 UUID。")
    event_id: str = Field(description="原样返回合作方提交的事件唯一编号。")
    event_type: ExternalInboundEventType = Field(description="本次已接收的入站事件类型。")
    status: ExternalInboundEventStatus = Field(
        description="事件应用状态；APPLIED 仅表示已可靠落库和应用，不表示履约验证完成。"
    )
    cooperation_task_id: str | None = Field(
        default=None,
        description="关联的 onlineMINI 内部任务 UUID；事件未能关联任务时为 null。",
    )
    accepted_at: datetime = Field(
        description="onlineMINI 接收并持久化事件的 UTC 时间（ISO 8601）。"
    )


class ExternalCooperationTaskView(ExternalApiModel):
    id: str = Field(description="onlineMINI 内部合作任务 UUID。")
    app_id: str = Field(description="通过 HMAC 鉴权识别的合作方应用 ID。")
    external_activity_id: str = Field(description="合作方活动编号。")
    cooperation_id: str = Field(description="合作方合作单编号。")
    kol_id: str = Field(description="合作方内部达人编号。")
    douyin_account: str = Field(description="用于蝉妈妈查询的达人抖音号。")
    goods_id: str = Field(description="待精确匹配的抖音原始 product_id 字符串。")
    verification_start_date: date = Field(description="验证开始自然日（含当日）。")
    verification_end_date: date = Field(description="验证结束自然日（含当日）。")
    timezone: str = Field(description="验证日期窗口时区；当前为 Asia/Shanghai。")
    claimed_at: datetime = Field(
        description="合作方提交的领取时刻；响应统一序列化为 UTC ISO 8601。"
    )
    status: ExternalCooperationStatus = Field(
        description=(
            "任务状态：RECEIVED、VERIFYING、COMPLETED、NOT_COMPLETED、UNRESOLVED "
            "或 CANCELLED。VERIFYING 表示仍在轮询或等待可查询数据。"
        )
    )
    current_result_version: int = Field(
        description="当前终态结果版本；0 表示尚未产生终态，正整数表示已有结果。"
    )
    activity_id: str = Field(description="onlineMINI 内部活动 UUID。")
    activity_member_id: str | None = Field(
        default=None,
        description="onlineMINI 内部活动成员 UUID；尚未建立成员关系时为 null。",
    )
    cancelled_at: datetime | None = Field(
        default=None,
        description="任务取消时间（UTC）；未取消时为 null。",
    )
    cancellation_reason: str | None = Field(
        default=None,
        description="任务取消原因；未取消时为 null。",
    )
    last_result_at: datetime | None = Field(
        default=None,
        description="最近一次终态或更正结果生成时间（UTC）；尚无结果时为 null。",
    )
    created_at: datetime = Field(description="任务创建时间（UTC）。")
    updated_at: datetime = Field(description="任务最近更新时间（UTC）。")


class ExternalResultPayload(ExternalApiModel):
    event_id: str = Field(description="onlineMINI 生成的结果事件唯一编号，用于回调幂等。")
    event_type: ExternalResultEventType = Field(
        description="结果事件类型：首次终态为 RESULT_FINALIZED，更正为 RESULT_CORRECTED。"
    )
    result_version: int = Field(
        ge=1,
        description="同一任务严格递增的结果版本；合作方只应应用收到的最高版本。",
    )
    external_activity_id: str = Field(description="合作方活动编号。")
    cooperation_id: str = Field(description="合作方合作单编号。")
    kol_id: str = Field(description="合作方内部达人编号。")
    goods_id: str = Field(description="本次结论对应的目标 product_id 字符串。")
    result: ExternalResult = Field(
        description="终态结论：COMPLETED、NOT_COMPLETED、UNRESOLVED 或 CANCELLED。"
    )
    verification_start_date: date = Field(description="本次结算的验证开始自然日（含）。")
    verification_end_date: date = Field(description="本次结算的验证结束自然日（含）。")
    evidence_date: date | None = Field(
        default=None,
        description="证据可精确归属的自然日；只能定位到查询窗口时为 null，不得推测。",
    )
    verified_at: datetime = Field(description="onlineMINI 生成本版本结论的 UTC 时间。")
    evidence_source: str = Field(
        description="证据来源标识；当前自动验证为 CHANMAMA_DAILY_PRODUCTS。"
    )
    data_quality: DataQuality = Field(
        description="证据质量：GOOD 表示完整可靠，DEGRADED 表示存在数据质量警告。"
    )
    reason_code: str = Field(
        description="机器可读的结论原因码，例如 PRODUCT_ID_MATCHED。"
    )


class ExternalCooperationResultView(ExternalResultPayload):
    id: str = Field(description="onlineMINI 内部结果记录 UUID。")
    cooperation_task_id: str = Field(description="该结果所属的 onlineMINI 内部任务 UUID。")
    created_at: datetime = Field(description="结果记录创建时间（UTC）。")


class ExternalCallbackDeliveryView(ExternalApiModel):
    id: str = Field(description="onlineMINI 内部回调投递记录 UUID。")
    result_id: str = Field(description="本次投递对应的内部结果记录 UUID。")
    cooperation_task_id: str = Field(description="本次投递对应的内部合作任务 UUID。")
    event_id: str = Field(description="回调负载中的结果事件唯一编号。")
    status: ExternalCallbackStatus = Field(
        description="投递状态：PENDING、IN_FLIGHT、RETRY、DELIVERED 或 DEAD。"
    )
    attempt_count: int = Field(description="该投递生命周期内累计尝试次数。")
    cycle_attempt_count: int = Field(description="当前自动重试周期内的尝试次数。")
    max_attempts: int = Field(description="当前重试周期允许的最大尝试次数。")
    next_attempt_at: datetime = Field(description="下一次计划投递时间（UTC）。")
    last_attempt_at: datetime | None = Field(
        default=None,
        description="最近一次实际投递时间（UTC）；尚未尝试时为 null。",
    )
    last_http_status: int | None = Field(
        default=None,
        description="最近一次收到的 HTTP 状态码；未收到 HTTP 响应时为 null。",
    )
    last_error_type: str | None = Field(
        default=None,
        description="最近一次投递失败类型；无失败记录时为 null。",
    )
    last_error: str | None = Field(
        default=None,
        description="最近一次投递失败摘要；无失败记录时为 null。",
    )
    delivered_at: datetime | None = Field(
        default=None,
        description="合作方成功确认回调的时间（UTC）；未成功时为 null。",
    )
    dead_at: datetime | None = Field(
        default=None,
        description="投递进入死信的时间（UTC）；未进入死信时为 null。",
    )
    manual_replay_count: int = Field(description="运维人工重放次数。")
    created_at: datetime = Field(description="投递记录创建时间（UTC）。")
    updated_at: datetime = Field(description="投递记录最近更新时间（UTC）。")


class ExternalVerificationProgressView(ExternalApiModel):
    phase: Literal[
        "WAITING_FOR_COMPLETE_DAY",
        "READY_TO_SCAN",
        "QUEUED",
        "SCANNING",
        "WAITING_NEXT_POLL",
        "TERMINAL",
    ] = Field(
        description=(
            "当前验证阶段：等待完整自然日、可扫描、已排队、扫描中、等待下次日轮询或已终态。"
        )
    )
    beijing_today: date = Field(description="生成响应时的北京时间自然日。")
    queryable_through_date: date | None = Field(
        default=None,
        description="蝉妈妈当前可查询到的最近完整自然日；尚无完整自然日可查时为 null。",
    )
    next_poll_at: datetime | None = Field(
        default=None,
        description="下一次计划日轮询时间（UTC）；已终态或已有扫描在执行时可为 null。",
    )
    final_poll_at: datetime = Field(
        description="验证结束日次日的最终计划轮询时间（UTC，对应北京时间 09:00）。"
    )
    scan_count: int = Field(description="该任务累计关联的扫描次数，包含未完成扫描。")
    complete_scan_count: int = Field(description="该任务累计关联的完整成功扫描次数。")
    last_scan_status: HistoryScanStatus | None = Field(
        default=None,
        description="最近一次扫描状态；尚未创建扫描时为 null。",
    )
    last_scan_query_start_date: date | None = Field(
        default=None,
        description="最近一次扫描查询窗口的开始自然日；尚无扫描时为 null。",
    )
    last_scan_query_end_date: date | None = Field(
        default=None,
        description="最近一次扫描查询窗口的结束自然日；尚无扫描时为 null。",
    )
    last_scan_started_at: datetime | None = Field(
        default=None,
        description="最近一次扫描开始时间（UTC）；尚未开始时为 null。",
    )
    last_scan_finished_at: datetime | None = Field(
        default=None,
        description="最近一次扫描完成时间（UTC）；尚未完成时为 null。",
    )
    covered_start_date: date | None = Field(
        default=None,
        description="累计连续完整覆盖区间的开始自然日；尚无完整覆盖时为 null。",
    )
    covered_end_date: date | None = Field(
        default=None,
        description="累计连续完整覆盖区间的结束自然日；尚无完整覆盖时为 null。",
    )
    coverage_complete: bool = Field(
        description="累计完整扫描是否已连续覆盖整个验证日期范围。"
    )


class ExternalCooperationStatusResponse(ExternalApiModel):
    task: ExternalCooperationTaskView = Field(description="合作任务当前状态和业务标识。")
    progress: ExternalVerificationProgressView = Field(
        description="当前验证进度快照；仅用于解释轮询阶段和覆盖度，不是业务终态。"
    )
    result: ExternalCooperationResultView | None = Field(
        default=None,
        description="最新终态结果；任务仍在验证且尚无终态时为 null。",
    )
    delivery: ExternalCallbackDeliveryView | None = Field(
        default=None,
        description="最新结果的回调投递状态；result 为 null 时必为 null。",
    )


class ExternalCallbackDeliveryList(ExternalApiModel):
    items: list[ExternalCallbackDeliveryView] = Field(description="回调投递记录列表。")
    total: int = Field(description="符合查询条件的回调投递记录总数。")


class ExternalCallbackAcknowledgement(ExternalApiModel):
    code: int = Field(description="合作方回调确认码；只有 0 表示业务接收成功。")
    message: str | None = Field(default=None, description="可选的回调确认说明。")


class ExternalCallbackReplayRequest(ApiModel):
    reason: Reason = Field(description="人工重放原因；用于不可删除审计。")

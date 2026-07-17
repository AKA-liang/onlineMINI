from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.enums import (
    DataQuality,
    ExternalCallbackAttemptOutcome,
    ExternalCallbackAttemptTrigger,
    ExternalCallbackStatus,
    ExternalCooperationStatus,
    ExternalInboundEventStatus,
    ExternalInboundEventType,
    ExternalResult,
    ExternalResultEventType,
)
from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, utc_now
from app.models.types import enum_type

if TYPE_CHECKING:
    from app.models.campaign import Activity, ActivityMember


class ExternalActivityMapping(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One partner activity mapped to one internal execution activity."""

    __tablename__ = "external_activity_mappings"
    __table_args__ = (
        UniqueConstraint("app_id", "external_activity_id"),
        UniqueConstraint("activity_id"),
        UniqueConstraint(
            "id",
            "app_id",
            "goods_id",
            "verification_start_date",
            "verification_end_date",
            "timezone",
        ),
        CheckConstraint("char_length(app_id) > 0", name="app_id_not_empty"),
        CheckConstraint(
            "char_length(external_activity_id) > 0",
            name="external_activity_id_not_empty",
        ),
        CheckConstraint("goods_id ~ '^[0-9]+$'", name="goods_id_digits"),
        CheckConstraint(
            "verification_end_date >= verification_start_date",
            name="valid_verification_window",
        ),
        CheckConstraint("timezone = 'Asia/Shanghai'", name="timezone_supported"),
        CheckConstraint("version > 0", name="version_positive"),
        Index(
            "ix_external_activity_mappings_window",
            "verification_start_date",
            "verification_end_date",
        ),
    )

    app_id: Mapped[str] = mapped_column(String(128), nullable=False)
    external_activity_id: Mapped[str] = mapped_column(String(255), nullable=False)
    activity_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("activities.id", ondelete="RESTRICT"), nullable=False
    )
    goods_id: Mapped[str] = mapped_column(String(64), nullable=False)
    verification_start_date: Mapped[date] = mapped_column(Date, nullable=False)
    verification_end_date: Mapped[date] = mapped_column(Date, nullable=False)
    timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, default="Asia/Shanghai", server_default="Asia/Shanghai"
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )

    activity: Mapped[Activity] = relationship()
    cooperation_tasks: Mapped[list[ExternalCooperationTask]] = relationship(
        back_populates="activity_mapping"
    )


class ExternalCooperationTask(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Partner-owned cooperation projected onto an internal activity member."""

    __tablename__ = "external_cooperation_tasks"
    __table_args__ = (
        UniqueConstraint("app_id", "cooperation_id", "kol_id"),
        UniqueConstraint("activity_member_id"),
        ForeignKeyConstraint(
            (
                "activity_mapping_id",
                "app_id",
                "goods_id",
                "verification_start_date",
                "verification_end_date",
                "timezone",
            ),
            (
                "external_activity_mappings.id",
                "external_activity_mappings.app_id",
                "external_activity_mappings.goods_id",
                "external_activity_mappings.verification_start_date",
                "external_activity_mappings.verification_end_date",
                "external_activity_mappings.timezone",
            ),
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint("char_length(app_id) > 0", name="app_id_not_empty"),
        CheckConstraint("char_length(cooperation_id) > 0", name="cooperation_id_not_empty"),
        CheckConstraint("char_length(kol_id) > 0", name="kol_id_not_empty"),
        CheckConstraint("char_length(douyin_account) > 0", name="douyin_account_not_empty"),
        CheckConstraint("goods_id ~ '^[0-9]+$'", name="goods_id_digits"),
        CheckConstraint(
            "verification_end_date >= verification_start_date",
            name="valid_verification_window",
        ),
        CheckConstraint("timezone = 'Asia/Shanghai'", name="timezone_supported"),
        CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="request_hash_sha256",
        ),
        CheckConstraint(
            "callback_url ~* '^https?://'", name="callback_url_http_or_https"
        ),
        CheckConstraint("current_result_version >= 0", name="result_version_nonnegative"),
        CheckConstraint("version > 0", name="version_positive"),
        Index("ix_external_cooperation_tasks_mapping_status", "activity_mapping_id", "status"),
        Index(
            "ix_external_cooperation_tasks_active_identity",
            "app_id",
            "kol_id",
            postgresql_where=text("status IN ('RECEIVED', 'VERIFYING')"),
        ),
        Index("ix_external_cooperation_tasks_status_created", "status", "created_at"),
    )

    activity_mapping_id: Mapped[str] = mapped_column(String(36), nullable=False)
    activity_member_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("activity_members.id", ondelete="RESTRICT")
    )
    app_id: Mapped[str] = mapped_column(String(128), nullable=False)
    cooperation_id: Mapped[str] = mapped_column(String(255), nullable=False)
    kol_id: Mapped[str] = mapped_column(String(255), nullable=False)
    douyin_account: Mapped[str] = mapped_column(String(128), nullable=False)
    goods_id: Mapped[str] = mapped_column(String(64), nullable=False)
    verification_start_date: Mapped[date] = mapped_column(Date, nullable=False)
    verification_end_date: Mapped[date] = mapped_column(Date, nullable=False)
    timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, default="Asia/Shanghai", server_default="Asia/Shanghai"
    )
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    callback_url: Mapped[str] = mapped_column(Text, nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[ExternalCooperationStatus] = mapped_column(
        enum_type(ExternalCooperationStatus, "external_cooperation_status"),
        nullable=False,
        default=ExternalCooperationStatus.RECEIVED,
        server_default=text("'RECEIVED'"),
    )
    current_result_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    last_result_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancellation_reason: Mapped[str | None] = mapped_column(Text)
    window_extended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )

    activity_mapping: Mapped[ExternalActivityMapping] = relationship(
        back_populates="cooperation_tasks"
    )
    activity_member: Mapped[ActivityMember | None] = relationship()
    inbound_events: Mapped[list[ExternalInboundEvent]] = relationship(
        back_populates="cooperation_task"
    )
    results: Mapped[list[ExternalCooperationResult]] = relationship(
        back_populates="cooperation_task"
    )


class ExternalRequestNonce(UUIDPrimaryKeyMixin, Base):
    """Durable replay guard for accepted signed inbound requests."""

    __tablename__ = "external_request_nonces"
    __table_args__ = (
        UniqueConstraint("app_id", "nonce"),
        CheckConstraint("char_length(app_id) > 0", name="app_id_not_empty"),
        CheckConstraint("char_length(nonce) >= 8", name="nonce_min_length"),
        CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="request_hash_sha256",
        ),
        Index("ix_external_request_nonces_expires_at", "expires_at"),
    )

    app_id: Mapped[str] = mapped_column(String(128), nullable=False)
    nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    signature_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ExternalInboundEvent(UUIDPrimaryKeyMixin, Base):
    """Immutable accepted partner event and processing receipt."""

    __tablename__ = "external_inbound_events"
    __table_args__ = (
        UniqueConstraint("app_id", "event_id"),
        CheckConstraint("char_length(app_id) > 0", name="app_id_not_empty"),
        CheckConstraint("char_length(event_id) > 0", name="event_id_not_empty"),
        CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="request_hash_sha256",
        ),
        Index("ix_external_inbound_events_task_time", "cooperation_task_id", "received_at"),
        Index(
            "ix_external_inbound_events_processing",
            "status",
            "received_at",
            postgresql_where=text("status IN ('RECEIVED', 'FAILED')"),
        ),
    )

    app_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_id: Mapped[str] = mapped_column(String(255), nullable=False)
    event_type: Mapped[ExternalInboundEventType] = mapped_column(
        enum_type(ExternalInboundEventType, "external_inbound_event_type"), nullable=False
    )
    status: Mapped[ExternalInboundEventStatus] = mapped_column(
        enum_type(ExternalInboundEventStatus, "external_inbound_event_status"),
        nullable=False,
        default=ExternalInboundEventStatus.RECEIVED,
        server_default=text("'RECEIVED'"),
    )
    activity_mapping_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("external_activity_mappings.id", ondelete="RESTRICT"), index=True
    )
    cooperation_task_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("external_cooperation_tasks.id", ondelete="RESTRICT")
    )
    request_nonce_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("external_request_nonces.id", ondelete="SET NULL"), index=True
    )
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    signature_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    request_nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_reason: Mapped[str | None] = mapped_column(Text)

    cooperation_task: Mapped[ExternalCooperationTask | None] = relationship(
        back_populates="inbound_events"
    )
    activity_mapping: Mapped[ExternalActivityMapping | None] = relationship()
    request_nonce_record: Mapped[ExternalRequestNonce | None] = relationship()


class ExternalCooperationResult(UUIDPrimaryKeyMixin, Base):
    """Immutable versioned business result from automatic or manual settlement."""

    __tablename__ = "external_cooperation_results"
    __table_args__ = (
        UniqueConstraint("cooperation_task_id", "result_version"),
        UniqueConstraint("event_id"),
        CheckConstraint("result_version > 0", name="result_version_positive"),
        CheckConstraint("char_length(event_id) > 0", name="event_id_not_empty"),
        CheckConstraint("char_length(evidence_source) > 0", name="evidence_source_not_empty"),
        CheckConstraint("char_length(reason_code) > 0", name="reason_code_not_empty"),
        Index("ix_external_cooperation_results_task_time", "cooperation_task_id", "created_at"),
    )

    cooperation_task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("external_cooperation_tasks.id", ondelete="RESTRICT"), nullable=False
    )
    result_version: Mapped[int] = mapped_column(Integer, nullable=False)
    event_id: Mapped[str] = mapped_column(String(255), nullable=False)
    event_type: Mapped[ExternalResultEventType] = mapped_column(
        enum_type(ExternalResultEventType, "external_result_event_type"), nullable=False
    )
    result: Mapped[ExternalResult] = mapped_column(
        enum_type(ExternalResult, "external_result"), nullable=False
    )
    evidence_date: Mapped[date | None] = mapped_column(Date)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    evidence_source: Mapped[str] = mapped_column(String(128), nullable=False)
    data_quality: Mapped[DataQuality] = mapped_column(
        enum_type(DataQuality, "external_result_data_quality"), nullable=False
    )
    reason_code: Mapped[str] = mapped_column(String(128), nullable=False)
    evidence: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'::json")
    )
    source_adjudication_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("manual_adjudications.id", ondelete="SET NULL"), index=True
    )
    corrects_result_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("external_cooperation_results.id", ondelete="RESTRICT"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )

    cooperation_task: Mapped[ExternalCooperationTask] = relationship(back_populates="results")
    callback_delivery: Mapped[ExternalCallbackDelivery | None] = relationship(
        back_populates="result", uselist=False
    )


class ExternalCallbackDelivery(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Current callback state; payload and target are snapshots for deterministic retries."""

    __tablename__ = "external_callback_deliveries"
    __table_args__ = (
        UniqueConstraint("result_id"),
        UniqueConstraint("event_id"),
        CheckConstraint("attempt_count >= 0", name="attempt_count_nonnegative"),
        CheckConstraint("cycle_attempt_count >= 0", name="cycle_attempt_count_nonnegative"),
        CheckConstraint("max_attempts > 0", name="max_attempts_positive"),
        CheckConstraint("manual_replay_count >= 0", name="manual_replay_count_nonnegative"),
        CheckConstraint(
            "last_http_status IS NULL OR last_http_status BETWEEN 100 AND 599",
            name="last_http_status_valid",
        ),
        CheckConstraint(
            "(lease_owner IS NULL) = (lease_expires_at IS NULL)",
            name="lease_fields_consistent",
        ),
        CheckConstraint(
            "callback_url ~* '^https?://'", name="callback_url_http_or_https"
        ),
        Index(
            "ix_external_callback_deliveries_dispatch",
            "status",
            "next_attempt_at",
            "created_at",
            postgresql_where=text("status IN ('PENDING', 'RETRY')"),
        ),
        Index(
            "ix_external_callback_deliveries_lease_recovery",
            "lease_expires_at",
            postgresql_where=text("status = 'IN_FLIGHT'"),
        ),
        Index("ix_external_callback_deliveries_task", "cooperation_task_id", "created_at"),
    )

    result_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("external_cooperation_results.id", ondelete="RESTRICT"),
        nullable=False,
    )
    cooperation_task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("external_cooperation_tasks.id", ondelete="RESTRICT"), nullable=False
    )
    event_id: Mapped[str] = mapped_column(String(255), nullable=False)
    callback_url: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[ExternalCallbackStatus] = mapped_column(
        enum_type(ExternalCallbackStatus, "external_callback_status"),
        nullable=False,
        default=ExternalCallbackStatus.PENDING,
        server_default=text("'PENDING'"),
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    cycle_attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=8, server_default=text("8")
    )
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(255))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_http_status: Mapped[int | None] = mapped_column(SmallInteger)
    last_response_body: Mapped[str | None] = mapped_column(Text)
    last_error_type: Mapped[str | None] = mapped_column(String(128))
    last_error: Mapped[str | None] = mapped_column(Text)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dead_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    manual_replay_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    last_replayed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_replayed_by_api_credential_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("api_credentials.id", ondelete="RESTRICT"), index=True
    )

    result: Mapped[ExternalCooperationResult] = relationship(back_populates="callback_delivery")
    attempts: Mapped[list[ExternalCallbackAttempt]] = relationship(
        back_populates="delivery", order_by="ExternalCallbackAttempt.attempt_number"
    )


class ExternalCallbackAttempt(UUIDPrimaryKeyMixin, Base):
    """Append-only callback attempt audit, including manual replays."""

    __tablename__ = "external_callback_attempts"
    __table_args__ = (
        UniqueConstraint("delivery_id", "attempt_number"),
        UniqueConstraint("request_nonce"),
        CheckConstraint("attempt_number > 0", name="attempt_number_positive"),
        CheckConstraint(
            "http_status IS NULL OR http_status BETWEEN 100 AND 599",
            name="http_status_valid",
        ),
        CheckConstraint("duration_ms IS NULL OR duration_ms >= 0", name="duration_nonnegative"),
        Index("ix_external_callback_attempts_delivery_time", "delivery_id", "started_at"),
    )

    delivery_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("external_callback_deliveries.id", ondelete="CASCADE"),
        nullable=False,
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    trigger: Mapped[ExternalCallbackAttemptTrigger] = mapped_column(
        enum_type(ExternalCallbackAttemptTrigger, "external_callback_attempt_trigger"),
        nullable=False,
    )
    request_timestamp: Mapped[int] = mapped_column(BigInteger, nullable=False)
    request_nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[ExternalCallbackAttemptOutcome | None] = mapped_column(
        enum_type(ExternalCallbackAttemptOutcome, "external_callback_attempt_outcome")
    )
    http_status: Mapped[int | None] = mapped_column(SmallInteger)
    response_body: Mapped[str | None] = mapped_column(Text)
    error_type: Mapped[str | None] = mapped_column(String(128))
    error_message: Mapped[str | None] = mapped_column(Text)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )

    delivery: Mapped[ExternalCallbackDelivery] = relationship(back_populates="attempts")

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.enums import (
    DataQuality,
    HistoryConsumerStatus,
    HistoryScanScope,
    HistoryScanStatus,
)
from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.types import enum_type


class HistoryProductScan(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "history_product_scans"
    __table_args__ = (
        UniqueConstraint("dedupe_key"),
        CheckConstraint("query_end_date >= query_start_date", name="valid_date_window"),
        CheckConstraint("page_size > 0", name="page_size_positive"),
        CheckConstraint("attempt_count >= 0", name="attempt_count_nonnegative"),
        CheckConstraint(
            "complete_attempt_count >= 0",
            name="complete_attempt_count_nonnegative",
        ),
        CheckConstraint("pages_fetched >= 0", name="pages_fetched_nonnegative"),
        CheckConstraint("records_fetched >= 0", name="records_fetched_nonnegative"),
        CheckConstraint(
            "expected_pages IS NULL OR expected_pages >= 0",
            name="expected_pages_nonnegative",
        ),
        CheckConstraint("lease_generation >= 0", name="lease_generation_nonnegative"),
        CheckConstraint(
            "(lease_owner IS NULL) = (lease_token IS NULL) "
            "AND (lease_owner IS NULL) = (lease_expires_at IS NULL)",
            name="lease_fields_consistent",
        ),
        Index("ix_history_scans_dispatch", "status", "available_at", "created_at"),
        Index(
            "ix_history_scans_lease_recovery",
            "lease_expires_at",
            postgresql_where=text("status = 'RUNNING'"),
        ),
        Index(
            "ix_history_scans_influencer_window",
            "influencer_id",
            "query_start_date",
            "query_end_date",
        ),
    )

    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    influencer_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("influencers.id", ondelete="CASCADE"), nullable=False
    )
    scope: Mapped[HistoryScanScope] = mapped_column(
        enum_type(HistoryScanScope, "history_scan_scope"), nullable=False
    )
    status: Mapped[HistoryScanStatus] = mapped_column(
        enum_type(HistoryScanStatus, "history_scan_status"), nullable=False
    )
    query_start_date: Mapped[date] = mapped_column(Date, nullable=False)
    query_end_date: Mapped[date] = mapped_column(Date, nullable=False)
    author_id: Mapped[str | None] = mapped_column(String(255))
    account_id: Mapped[str | None] = mapped_column(String(128))
    page_size: Mapped[int] = mapped_column(Integer, nullable=False, default=50)
    expected_pages: Mapped[int | None] = mapped_column(Integer)
    pages_fetched: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    records_fetched: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    complete_attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    is_complete: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    contract_version: Mapped[str] = mapped_column(
        String(64), nullable=False, default="chanmama-product-analysis-v1"
    )
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    lease_owner: Mapped[str | None] = mapped_column(String(255))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    lease_generation: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    termination_reason: Mapped[str | None] = mapped_column(String(64))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    last_error_message: Mapped[str | None] = mapped_column(Text)

    pages: Mapped[list["HistoryProductScanPage"]] = relationship(
        back_populates="scan", cascade="all, delete-orphan"
    )
    observations: Mapped[list["HistoryProductObservation"]] = relationship(
        back_populates="scan", cascade="all, delete-orphan"
    )
    consumers: Mapped[list["HistoryScanConsumer"]] = relationship(
        back_populates="scan", cascade="all, delete-orphan"
    )


class HistoryProductScanPage(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "history_product_scan_pages"
    __table_args__ = (
        UniqueConstraint("scan_id", "attempt_generation", "page_number"),
        CheckConstraint("attempt_generation >= 0", name="attempt_generation_nonnegative"),
        CheckConstraint("page_number > 0", name="page_number_positive"),
        CheckConstraint("record_count >= 0", name="record_count_nonnegative"),
        CheckConstraint(
            "response_sha256 ~ '^[0-9a-f]{64}$'",
            name="response_sha256_valid",
        ),
        Index("ix_history_scan_pages_scan", "scan_id", "page_number"),
    )

    scan_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("history_product_scans.id", ondelete="CASCADE"), nullable=False
    )
    attempt_generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)
    record_count: Mapped[int] = mapped_column(Integer, nullable=False)
    reported_total_pages: Mapped[int] = mapped_column(Integer, nullable=False)
    response_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    scan: Mapped[HistoryProductScan] = relationship(back_populates="pages")


class HistoryProductObservation(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "history_product_observations"
    __table_args__ = (
        UniqueConstraint("source_observation_id"),
        CheckConstraint("product_id ~ '^[0-9]+$'", name="product_id_digits"),
        CheckConstraint("evidence_upper_at >= evidence_lower_at", name="valid_evidence_window"),
        Index(
            "ix_history_product_observations_match",
            "influencer_id",
            "product_id",
            "query_start_date",
            "query_end_date",
        ),
        Index(
            "ix_history_product_observations_scan_product",
            "scan_id",
            "product_id",
            "captured_at",
        ),
        Index("ix_history_product_observations_page", "page_id"),
    )

    scan_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("history_product_scans.id", ondelete="CASCADE"), nullable=False
    )
    page_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("history_product_scan_pages.id", ondelete="CASCADE"), nullable=False
    )
    influencer_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("influencers.id", ondelete="CASCADE"), nullable=False
    )
    source_observation_id: Mapped[str] = mapped_column(String(255), nullable=False)
    product_id: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str | None] = mapped_column(String(1024))
    product_url: Mapped[str | None] = mapped_column(Text)
    image_url: Mapped[str | None] = mapped_column(Text)
    shop_id: Mapped[str | None] = mapped_column(String(255))
    shop_name: Mapped[str | None] = mapped_column(String(512))
    provider_product_id: Mapped[str | None] = mapped_column(String(255))
    query_start_date: Mapped[date] = mapped_column(Date, nullable=False)
    query_end_date: Mapped[date] = mapped_column(Date, nullable=False)
    evidence_lower_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    evidence_upper_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    temporal_precision: Mapped[str] = mapped_column(String(32), nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    data_quality: Mapped[DataQuality] = mapped_column(
        enum_type(DataQuality, "history_product_data_quality"),
        nullable=False,
        default=DataQuality.DEGRADED,
        server_default=text("'DEGRADED'"),
    )
    raw_summary: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'::json")
    )

    scan: Mapped[HistoryProductScan] = relationship(back_populates="observations")


class HistoryScanConsumer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "history_scan_consumers"
    __table_args__ = (
        UniqueConstraint("scan_id", "activity_member_id"),
        CheckConstraint("target_product_id ~ '^[0-9]+$'", name="target_product_id_digits"),
        Index("ix_history_consumers_activity_status", "activity_id", "status"),
        Index(
            "ix_history_consumers_member_time",
            "activity_member_id",
            "created_at",
        ),
        Index("ix_history_consumers_matched_observation", "matched_observation_id"),
    )

    scan_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("history_product_scans.id", ondelete="CASCADE"), nullable=False
    )
    activity_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("activities.id", ondelete="CASCADE"), nullable=False
    )
    activity_member_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("activity_members.id", ondelete="CASCADE"), nullable=False
    )
    target_product_id: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[HistoryConsumerStatus] = mapped_column(
        enum_type(HistoryConsumerStatus, "history_consumer_status"), nullable=False
    )
    matched_observation_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("history_product_observations.id", ondelete="SET NULL")
    )
    evaluated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(Text)

    scan: Mapped[HistoryProductScan] = relationship(back_populates="consumers")

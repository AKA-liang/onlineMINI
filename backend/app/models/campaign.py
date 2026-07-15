from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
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

from app.enums import ActivityStatus, DataQuality, IdentityKind, MemberStatus, Provider
from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.types import enum_type


class Influencer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "influencers"
    __table_args__ = (
        UniqueConstraint("douyin_account_normalized"),
        CheckConstraint(
            "char_length(douyin_account_normalized) > 0",
            name="douyin_account_not_empty",
        ),
    )

    douyin_account: Mapped[str] = mapped_column(String(128), nullable=False)
    douyin_account_normalized: Mapped[str] = mapped_column(String(128), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(255))
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )

    identities: Mapped[list["InfluencerIdentity"]] = relationship(
        back_populates="influencer", cascade="all, delete-orphan"
    )
    activity_memberships: Mapped[list["ActivityMember"]] = relationship(back_populates="influencer")


class InfluencerIdentity(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "influencer_identities"
    __table_args__ = (
        UniqueConstraint("provider", "kind", "value_normalized"),
        UniqueConstraint("influencer_id", "provider", "kind"),
        CheckConstraint("char_length(value_normalized) > 0", name="value_not_empty"),
    )

    influencer_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("influencers.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[Provider] = mapped_column(enum_type(Provider, "provider"), nullable=False)
    kind: Mapped[IdentityKind] = mapped_column(
        enum_type(IdentityKind, "identity_kind"), nullable=False
    )
    value: Mapped[str] = mapped_column(String(255), nullable=False)
    value_normalized: Mapped[str] = mapped_column(String(255), nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'::json")
    )

    influencer: Mapped[Influencer] = relationship(back_populates="identities")


class Activity(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "activities"
    __table_args__ = (
        CheckConstraint("end_at > start_at", name="valid_window"),
        CheckConstraint("char_length(product_id) > 0", name="product_id_not_empty"),
        CheckConstraint("product_id ~ '^[0-9]+$'", name="product_id_digits"),
        CheckConstraint("version > 0", name="version_positive"),
        Index("ix_activities_status_window", "status", "start_at", "end_at"),
        Index("ix_activities_status_end", "status", "end_at"),
        Index("ix_activities_product_window", "product_id", "start_at", "end_at"),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    product_id: Mapped[str] = mapped_column(String(128), nullable=False)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[ActivityStatus] = mapped_column(
        enum_type(ActivityStatus, "activity_status"),
        nullable=False,
        default=ActivityStatus.SCHEDULED,
        server_default=text("'SCHEDULED'"),
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settling_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancellation_reason: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )

    members: Mapped[list["ActivityMember"]] = relationship(
        back_populates="activity", cascade="all, delete-orphan"
    )


class ActivityMember(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "activity_members"
    __table_args__ = (
        UniqueConstraint("activity_id", "influencer_id"),
        CheckConstraint("version > 0", name="version_positive"),
        Index("ix_activity_members_activity_status", "activity_id", "status"),
        Index("ix_activity_members_influencer", "influencer_id"),
        Index(
            "ix_activity_members_actionable",
            "influencer_id",
            "effective_at",
            postgresql_where=text("status IN ('PENDING', 'VERIFYING')"),
        ),
        Index(
            "ix_activity_members_terminal_materialization",
            "updated_at",
            "id",
            postgresql_where=text(
                "status IN ('COMPLETED', 'NOT_COMPLETED', 'UNRESOLVED', 'CANCELLED', 'EXEMPT')"
            ),
        ),
    )

    activity_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("activities.id", ondelete="CASCADE"), nullable=False
    )
    influencer_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("influencers.id", ondelete="RESTRICT"), nullable=False
    )
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[MemberStatus] = mapped_column(
        enum_type(MemberStatus, "member_status"),
        nullable=False,
        default=MemberStatus.PENDING,
        server_default=text("'PENDING'"),
    )
    data_quality: Mapped[DataQuality] = mapped_column(
        enum_type(DataQuality, "data_quality"),
        nullable=False,
        default=DataQuality.GOOD,
        server_default=text("'GOOD'"),
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancellation_reason: Mapped[str | None] = mapped_column(Text)
    status_reason: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )

    activity: Mapped[Activity] = relationship(back_populates="members")
    influencer: Mapped[Influencer] = relationship(back_populates="activity_memberships")

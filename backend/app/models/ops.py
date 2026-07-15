from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.enums import AdjudicationDecision
from app.models.base import Base, UUIDPrimaryKeyMixin, utc_now
from app.models.types import enum_type


class ManualAdjudication(UUIDPrimaryKeyMixin, Base):
    """Append-only operator correction; credentials are revoked, never deleted."""

    __tablename__ = "manual_adjudications"
    __table_args__ = (
        Index("ix_manual_adjudications_member_time", "activity_member_id", "created_at"),
    )

    activity_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("activities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    activity_member_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("activity_members.id", ondelete="CASCADE"), nullable=False
    )
    decision: Mapped[AdjudicationDecision] = mapped_column(
        enum_type(AdjudicationDecision, "adjudication_decision"), nullable=False
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'::json")
    )
    adjudicated_by_api_credential_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("api_credentials.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class AuditLog(UUIDPrimaryKeyMixin, Base):
    """Immutable audit entry for private API and external-HMAC actors."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_resource", "resource_type", "resource_id", "created_at"),
        Index("ix_audit_logs_actor", "actor_api_credential_id", "created_at"),
        Index("ix_audit_logs_created_at", "created_at"),
    )

    actor_api_credential_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("api_credentials.id", ondelete="RESTRICT")
    )
    actor_external_app_id: Mapped[str | None] = mapped_column(String(128), index=True)
    actor_system_id: Mapped[str | None] = mapped_column(String(128), index=True)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(128), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(String(255))
    before: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    reason: Mapped[str | None] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(String(128))
    correlation_id: Mapped[str | None] = mapped_column(String(128))
    ip_address: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(1024))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLog


def now_utc() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class ActorContext:
    """Database-safe actor identity without a browser-user dependency."""

    api_credential_id: str | None = None
    external_app_id: str | None = None
    system_actor: str | None = None

    def __post_init__(self) -> None:
        if (
            sum(
                bool(value)
                for value in (
                    self.api_credential_id,
                    self.external_app_id,
                    self.system_actor,
                )
            )
            != 1
        ):
            raise ValueError("exactly one actor identity must be supplied")

    @property
    def fingerprint(self) -> str:
        if self.api_credential_id:
            return f"credential:{self.api_credential_id}"
        if self.external_app_id:
            return f"external:{self.external_app_id}"
        return f"system:{self.system_actor}"


def add_audit(
    session: AsyncSession,
    *,
    actor: ActorContext,
    action: str,
    resource_type: str,
    resource_id: str | None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    reason: str | None = None,
    request_id: str | None = None,
) -> AuditLog:
    audit = AuditLog(
        actor_api_credential_id=actor.api_credential_id,
        actor_external_app_id=actor.external_app_id,
        actor_system_id=actor.system_actor,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        before=before,
        after=after,
        reason=reason,
        request_id=request_id,
        created_at=now_utc(),
    )
    session.add(audit)
    return audit

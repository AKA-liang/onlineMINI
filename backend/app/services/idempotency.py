from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import IdempotencyRecord
from app.models.base import new_uuid
from app.services.errors import IdempotencyConflict
from app.services.events import now_utc


def payload_hash(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


@dataclass(slots=True)
class IdempotencyClaim:
    record: IdempotencyRecord
    replay: bool


async def claim(
    session: AsyncSession,
    *,
    actor: str,
    scope: str,
    key: str,
    payload: Any,
) -> IdempotencyClaim:
    digest = payload_hash(payload)
    existing = await session.scalar(
        select(IdempotencyRecord)
        .where(
            IdempotencyRecord.actor_fingerprint == actor,
            IdempotencyRecord.scope == scope,
            IdempotencyRecord.idempotency_key == key,
        )
        .with_for_update()
    )
    if existing:
        if existing.request_hash != digest:
            raise IdempotencyConflict("idempotency key was already used with another payload")
        return IdempotencyClaim(existing, existing.response_status is not None)
    record_id = new_uuid()
    await session.execute(
        insert(IdempotencyRecord)
        .values(
            id=record_id,
            actor_fingerprint=actor,
            scope=scope,
            idempotency_key=key,
            request_hash=digest,
            created_at=now_utc(),
            expires_at=now_utc() + timedelta(hours=24),
        )
        .on_conflict_do_nothing(index_elements=["actor_fingerprint", "scope", "idempotency_key"])
    )
    record = await session.scalar(
        select(IdempotencyRecord)
        .where(
            IdempotencyRecord.actor_fingerprint == actor,
            IdempotencyRecord.scope == scope,
            IdempotencyRecord.idempotency_key == key,
        )
        .with_for_update()
    )
    if record is None:  # pragma: no cover - database invariant
        raise RuntimeError("idempotency record insert disappeared")
    if record.request_hash != digest:
        raise IdempotencyConflict("idempotency key was already used with another payload")
    return IdempotencyClaim(record, record.id != record_id and record.response_status is not None)


def complete(
    record: IdempotencyRecord,
    *,
    status_code: int,
    body: dict[str, Any],
    resource_id: str | None = None,
) -> None:
    record.response_status = status_code
    record.response_body = body
    record.resource_id = resource_id

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import IdempotencyRecord
from app.security import Principal
from app.services import idempotency


async def begin_write(
    session: AsyncSession,
    principal: Principal,
    scope: str,
    key: str,
    payload: BaseModel | dict[str, Any],
) -> tuple[IdempotencyRecord, JSONResponse | None]:
    data = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload
    result = await idempotency.claim(
        session,
        actor=principal.fingerprint,
        scope=scope,
        key=key,
        payload=data,
    )
    if result.replay:
        return result.record, JSONResponse(
            status_code=result.record.response_status or 200,
            content=result.record.response_body,
            headers={"Idempotent-Replay": "true"},
        )
    return result.record, None


def finish_write(
    record: IdempotencyRecord,
    body: BaseModel | dict[str, Any],
    status_code: int = 200,
    resource_id: str | None = None,
) -> dict[str, Any]:
    data = body.model_dump(mode="json") if isinstance(body, BaseModel) else body
    idempotency.complete(record, status_code=status_code, body=data, resource_id=resource_id)
    return data

# ruff: noqa: B008
from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.models import ApiCredential
from app.security import Principal, has_scope, verify_api_secret
from app.services.events import now_utc

bearer = HTTPBearer(auto_error=False)


async def db_session() -> AsyncIterator[AsyncSession]:
    async for session in get_session():
        yield session


async def current_principal(
    session: AsyncSession = Depends(db_session),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> Principal:
    if credentials is None or credentials.scheme.casefold() != "bearer":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "operations API credential required")
    prefix, separator, secret = credentials.credentials.partition(".")
    if not separator or len(prefix) < 8 or not secret:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid API credential")
    credential = await session.scalar(
        select(ApiCredential).where(ApiCredential.key_prefix == prefix)
    )
    now = now_utc()
    if (
        credential is None
        or credential.revoked_at is not None
        or (credential.expires_at is not None and credential.expires_at <= now)
        or not verify_api_secret(credential.secret_hash, secret)
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid API credential")
    principal = Principal(
        subject=credential.id,
        scopes=frozenset(credential.scopes),
        authentication="api_key",
    )
    credential.last_used_at = now
    await session.commit()
    return principal


def require_scope(scope: str) -> Callable[..., Awaitable[Principal]]:
    async def dependency(principal: Principal = Depends(current_principal)) -> Principal:
        if not has_scope(principal, scope):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "insufficient permission")
        return principal

    return dependency


def idempotency_key(
    value: str | None = Header(default=None, alias="Idempotency-Key"),
) -> str:
    if value is None or not 1 <= len(value) <= 255:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Idempotency-Key is required")
    return value

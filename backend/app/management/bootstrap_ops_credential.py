"""Explicit one-shot bootstrap for the first operations API credential.

This module is intentionally not invoked by application startup. Run it once
after migrations, capture the token from stdout, then remove bootstrap secrets
from the deployment environment.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys

from sqlalchemy import select

from app.database import AsyncSessionFactory, engine
from app.models import ApiCredential
from app.schemas.ops import OPS_SCOPES
from app.security import hash_api_secret
from app.services.events import ActorContext, add_audit


async def bootstrap() -> str:
    name = os.getenv("BOOTSTRAP_OPS_CREDENTIAL_NAME", "liangtao-ops").strip()
    supplied_secret = os.getenv("BOOTSTRAP_OPS_CREDENTIAL_SECRET", "").strip()
    raw_scopes = os.getenv("BOOTSTRAP_OPS_CREDENTIAL_SCOPES", ",".join(sorted(OPS_SCOPES)))
    scopes = (
        sorted(OPS_SCOPES)
        if raw_scopes.strip() == "*"
        else sorted({value.strip() for value in raw_scopes.split(",") if value.strip()})
    )
    if not name:
        raise RuntimeError("BOOTSTRAP_OPS_CREDENTIAL_NAME cannot be blank")
    if not scopes or not set(scopes) <= OPS_SCOPES:
        raise RuntimeError("BOOTSTRAP_OPS_CREDENTIAL_SCOPES contains an unsupported scope")
    if supplied_secret and len(supplied_secret) < 32:
        raise RuntimeError("BOOTSTRAP_OPS_CREDENTIAL_SECRET must contain at least 32 characters")

    async with AsyncSessionFactory() as session, session.begin():
        existing = await session.scalar(
            select(ApiCredential.id).where(ApiCredential.name == name).limit(1)
        )
        if existing is not None:
            raise RuntimeError(
                "a credential with this bootstrap name already exists; revoke it and use a new name"
            )
        for _ in range(8):
            prefix = f"om_{secrets.token_urlsafe(9)}"[:20]
            if not await session.scalar(
                select(ApiCredential.id).where(ApiCredential.key_prefix == prefix)
            ):
                break
        else:
            raise RuntimeError("could not allocate an operations credential prefix")
        secret = supplied_secret or secrets.token_urlsafe(32)
        credential = ApiCredential(
            name=name,
            key_prefix=prefix,
            secret_hash=hash_api_secret(secret),
            scopes=scopes,
            expires_at=None,
        )
        session.add(credential)
        await session.flush()
        add_audit(
            session,
            actor=ActorContext(system_actor="bootstrap"),
            action="ops.credential_bootstrapped",
            resource_type="api_credential",
            resource_id=credential.id,
            after={"name": name, "scopes": scopes},
            reason="explicit initial operations credential bootstrap",
        )
    return f"{prefix}.{secret}"


async def _run() -> str:
    try:
        return await bootstrap()
    finally:
        await engine.dispose()


def main() -> None:
    try:
        token = asyncio.run(_run())
    except Exception as exc:
        print(f"bootstrap failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print("Operations API token (shown once):")
    print(token)


if __name__ == "__main__":
    main()

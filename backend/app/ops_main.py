# ruff: noqa: B008
from __future__ import annotations

import time
from uuid import uuid4

from fastapi import Depends, FastAPI, Request, Response
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text

from app.api.ops import router as ops_router
from app.config import get_settings
from app.database import AsyncSessionFactory
from app.dependencies import require_scope
from app.metrics import (
    observe_http,
    refresh_business_metrics,
    refresh_chanmama_account_metrics,
    render_metrics,
)
from app.security import Principal
from app.services.errors import ServiceError

settings = get_settings()
app = FastAPI(
    title="onlineMINI Private Operations API",
    summary="Private operations surface for daily fulfilment verification",
    version="1.0.0",
    docs_url="/docs" if settings.environment != "production" else None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.environment != "production" else None,
)


@app.middleware("http")
async def request_context(request: Request, call_next):  # type: ignore[no-untyped-def]
    started = time.perf_counter()
    request_id = request.headers.get("X-Request-ID", str(uuid4()))[:128]
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    route = getattr(request.scope.get("route"), "path", "unmatched")
    observe_http(request.method, route, response.status_code, started)
    return response


@app.exception_handler(ServiceError)
async def service_error(_request: Request, exc: ServiceError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


@app.get("/health/live", include_in_schema=False)
async def liveness() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready", tags=["Health"])
async def readiness() -> JSONResponse:
    redis = Redis.from_url(settings.redis_url.get_secret_value())
    try:
        async with AsyncSessionFactory() as session:
            await session.execute(text("SELECT 1"))
        await redis.ping()
    except Exception:
        return JSONResponse(status_code=503, content={"status": "unavailable"})
    finally:
        await redis.aclose()
    # Chanmama account availability is deliberately not a readiness gate. An
    # upstream outage degrades results to UNRESOLVED without restarting the API.
    return JSONResponse(content={"status": "ready"})


@app.get("/metrics", tags=["Observability"])
async def metrics(
    _principal: Principal = Depends(require_scope("ops:read")),
) -> Response:
    async with AsyncSessionFactory() as session:
        await refresh_business_metrics(session)
    await refresh_chanmama_account_metrics()
    body, media_type = render_metrics()
    return Response(content=body, media_type=media_type)


app.include_router(ops_router, prefix="/api/v1")


def custom_openapi() -> dict[str, object]:
    if app.openapi_schema is not None:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        summary=app.summary,
        routes=app.routes,
    )
    scope_by_prefix = {
        "/api/v1/ops/scans/{scan_id}/retry": "ops:history:retry",
        "/api/v1/ops/callbacks/{delivery_id}/replay": "ops:callbacks:replay",
        "/api/v1/ops/members/{member_id}/adjudications": "ops:adjudicate",
        "/api/v1/ops/credentials": "ops:credentials:manage",
        "/api/v1/ops/credentials/{credential_id}/revoke": "ops:credentials:manage",
    }
    paths = schema.get("paths", {})
    assert isinstance(paths, dict)
    for path, operations in paths.items():
        if not isinstance(operations, dict):
            continue
        required = (
            None if str(path) == "/health/ready" else scope_by_prefix.get(str(path), "ops:read")
        )
        for operation in operations.values():
            if isinstance(operation, dict):
                operation["x-required-scopes"] = [] if required is None else [required]
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi  # type: ignore[method-assign]

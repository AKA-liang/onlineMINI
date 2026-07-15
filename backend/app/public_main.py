from __future__ import annotations

import time
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse

from app.api.external import router as external_router
from app.config import get_settings
from app.metrics import observe_http
from app.services.errors import ServiceError

settings = get_settings()
app = FastAPI(
    title="onlineMINI External Cooperation API",
    summary="Chanmama natural-day product fulfilment verification component",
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


app.include_router(external_router, prefix="/api/v1")


def custom_openapi() -> dict[str, object]:
    if app.openapi_schema is not None:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        summary=app.summary,
        routes=app.routes,
    )
    components = schema.setdefault("components", {})
    assert isinstance(components, dict)
    schemes = components.setdefault("securitySchemes", {})
    assert isinstance(schemes, dict)
    for key, header in {
        "HmacAppId": "X-JZSY-App-Id",
        "HmacTimestamp": "X-JZSY-Timestamp",
        "HmacNonce": "X-JZSY-Nonce",
        "HmacSignature": "X-JZSY-Sign",
    }.items():
        schemes[key] = {"type": "apiKey", "in": "header", "name": header}
    paths = schema.get("paths", {})
    assert isinstance(paths, dict)
    requirement: dict[str, list[str]] = {
        "HmacAppId": [],
        "HmacTimestamp": [],
        "HmacNonce": [],
        "HmacSignature": [],
    }
    for path, operations in paths.items():
        if not str(path).startswith("/api/v1/external/") or not isinstance(operations, dict):
            continue
        for operation in operations.values():
            if isinstance(operation, dict):
                operation["security"] = [requirement]
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi  # type: ignore[method-assign]

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterable
from dataclasses import dataclass
from typing import Any, cast

import httpcore
import httpx

from app.config import Settings, get_settings
from app.services.external_security import sign_external_body, validate_callback_target


@dataclass(frozen=True, slots=True)
class CallbackTransportResult:
    succeeded: bool
    status_code: int | None
    response_body: str | None
    error_code: str | None
    error_message: str | None
    duration_ms: int


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Connect only to the public addresses validated for the allowlisted host."""

    def __init__(self, hostname: str, addresses: tuple[str, ...]) -> None:
        self._hostname = hostname.rstrip(".").casefold()
        self._addresses = addresses
        self._backend = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore interface
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        if host.rstrip(".").casefold() != self._hostname:
            raise httpcore.ConnectError("callback connection escaped the pinned host")
        last_error: Exception | None = None
        for address in self._addresses:
            try:
                return await self._backend.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.NetworkError, OSError) as exc:
                last_error = exc
        raise httpcore.ConnectError("all pinned callback addresses failed") from last_error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore interface
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        del path, timeout, socket_options
        raise httpcore.UnsupportedProtocol("Unix sockets are forbidden for callbacks")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


async def _post_pinned(
    callback_url: str,
    *,
    raw_body: bytes,
    headers: dict[str, str],
    hostname: str,
    addresses: tuple[str, ...],
    timeout_seconds: int,
) -> tuple[int, str, Any]:
    backend = _PinnedNetworkBackend(hostname, addresses)
    timeout = float(timeout_seconds)
    pool = httpcore.AsyncConnectionPool(
        ssl_context=httpcore.default_ssl_context(),
        max_connections=1,
        max_keepalive_connections=0,
        network_backend=backend,
    )
    response_body = bytearray()
    async with pool:
        async with pool.stream(
            "POST",
            callback_url,
            headers=list(headers.items()),
            content=raw_body,
            extensions={
                "timeout": {
                    "connect": timeout,
                    "read": timeout,
                    "write": timeout,
                    "pool": timeout,
                }
            },
        ) as response:
            stream = cast(AsyncIterable[bytes], response.stream)
            async for chunk in stream:
                remaining = 8193 - len(response_body)
                if remaining > 0:
                    response_body.extend(chunk[:remaining])
                if len(response_body) >= 8193:
                    break
            status_code = response.status
    response_text = bytes(response_body[:8192]).decode("utf-8", errors="replace")
    try:
        response_payload = json.loads(response_text)
    except (json.JSONDecodeError, ValueError):
        response_payload = None
    return status_code, response_text, response_payload


def serialize_callback_payload(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


async def deliver_callback(
    callback_url: str,
    payload: dict[str, Any],
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
    resolved_addresses: tuple[str, ...] | None = None,
    request_timestamp: int | None = None,
    request_nonce: str | None = None,
) -> CallbackTransportResult:
    config = settings or get_settings()
    started = time.perf_counter()
    try:
        addresses = await validate_callback_target(
            callback_url,
            settings=config,
            resolved_addresses=resolved_addresses,
        )
        raw_body = serialize_callback_payload(payload)
        headers = sign_external_body(
            raw_body,
            settings=config,
            timestamp=request_timestamp,
            nonce=request_nonce,
        )
        if client is not None:
            response = await client.post(
                callback_url,
                content=raw_body,
                headers=headers,
                follow_redirects=False,
            )
            status_code = response.status_code
            response_text = response.content[:8192].decode("utf-8", errors="replace")
            try:
                response_payload = response.json()
            except (json.JSONDecodeError, ValueError):
                response_payload = None
        else:
            parsed_host = httpx.URL(callback_url).host
            status_code, response_text, response_payload = await _post_pinned(
                callback_url,
                raw_body=raw_body,
                headers=headers,
                hostname=parsed_host,
                addresses=addresses,
                timeout_seconds=config.external_callback_timeout_seconds,
            )
        if not 200 <= status_code < 300:
            return CallbackTransportResult(
                succeeded=False,
                status_code=status_code,
                response_body=response_text,
                error_code="CALLBACK_HTTP_ERROR",
                error_message=f"callback returned HTTP {status_code}",
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
        code = response_payload.get("code") if isinstance(response_payload, dict) else None
        if type(code) is not int or code != 0:
            return CallbackTransportResult(
                succeeded=False,
                status_code=status_code,
                response_body=response_text,
                error_code="CALLBACK_APPLICATION_ERROR",
                error_message="callback response must contain code=0",
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
        return CallbackTransportResult(
            succeeded=True,
            status_code=status_code,
            response_body=response_text,
            error_code=None,
            error_message=None,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    except httpx.TimeoutException as exc:
        return CallbackTransportResult(
            succeeded=False,
            status_code=None,
            response_body=None,
            error_code="CALLBACK_TIMEOUT",
            error_message=str(exc)[:2000],
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    except httpx.HTTPError as exc:
        return CallbackTransportResult(
            succeeded=False,
            status_code=None,
            response_body=None,
            error_code="CALLBACK_NETWORK_ERROR",
            error_message=str(exc)[:2000],
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    except httpcore.TimeoutException as exc:
        return CallbackTransportResult(
            succeeded=False,
            status_code=None,
            response_body=None,
            error_code="CALLBACK_TIMEOUT",
            error_message=str(exc)[:2000],
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    except (httpcore.NetworkError, httpcore.ProtocolError) as exc:
        return CallbackTransportResult(
            succeeded=False,
            status_code=None,
            response_body=None,
            error_code="CALLBACK_NETWORK_ERROR",
            error_message=str(exc)[:2000],
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    except (ValueError, OSError) as exc:
        return CallbackTransportResult(
            succeeded=False,
            status_code=None,
            response_body=None,
            error_code="CALLBACK_SECURITY_ERROR",
            error_message=str(exc)[:2000],
            duration_ms=int((time.perf_counter() - started) * 1000),
        )

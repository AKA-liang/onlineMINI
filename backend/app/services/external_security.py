from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import secrets
import socket
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import SplitResult, urlsplit

from app.config import Settings, get_settings


class ExternalSignatureError(ValueError):
    pass


class ExternalCallbackUrlError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ExternalHmacContext:
    app_id: str
    timestamp: int
    nonce: str
    signature: str
    body_sha256: str


def _signature_payload(app_id: str, timestamp: int, nonce: str, raw_body: bytes) -> bytes:
    prefix = f"{app_id}\n{timestamp}\n{nonce}\n".encode()
    return prefix + raw_body


def sign_external_body(
    raw_body: bytes,
    *,
    settings: Settings | None = None,
    timestamp: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    config = settings or get_settings()
    app_id = config.external_cooperation_app_id.strip()
    secret = config.external_cooperation_app_secret.get_secret_value()
    if not app_id or not secret:
        raise ExternalSignatureError("external cooperation signing is not configured")
    issued_at = int(time.time()) if timestamp is None else timestamp
    request_nonce = nonce or secrets.token_urlsafe(24)
    signature = hmac.new(
        secret.encode(),
        _signature_payload(app_id, issued_at, request_nonce, raw_body),
        hashlib.sha256,
    ).hexdigest()
    return {
        "X-JZSY-App-Id": app_id,
        "X-JZSY-Timestamp": str(issued_at),
        "X-JZSY-Nonce": request_nonce,
        "X-JZSY-Sign": signature,
        "Content-Type": "application/json",
    }


def verify_external_signature(
    headers: Mapping[str, str],
    raw_body: bytes,
    *,
    settings: Settings | None = None,
    now_timestamp: int | None = None,
) -> ExternalHmacContext:
    config = settings or get_settings()
    if not config.external_cooperation_enabled:
        raise ExternalSignatureError("external cooperation integration is disabled")

    app_id = headers.get("X-JZSY-App-Id", "").strip()
    timestamp_text = headers.get("X-JZSY-Timestamp", "").strip()
    nonce = headers.get("X-JZSY-Nonce", "").strip()
    supplied_signature = headers.get("X-JZSY-Sign", "").strip()
    if not app_id or not timestamp_text or not nonce or not supplied_signature:
        raise ExternalSignatureError("missing external signature headers")
    if app_id != config.external_cooperation_app_id.strip():
        raise ExternalSignatureError("unknown external application")
    try:
        timestamp = int(timestamp_text)
    except ValueError as exc:
        raise ExternalSignatureError("external timestamp must be integer seconds") from exc
    now = int(time.time()) if now_timestamp is None else now_timestamp
    if abs(now - timestamp) > config.external_hmac_max_skew_seconds:
        raise ExternalSignatureError("external timestamp is outside the allowed window")
    if not 8 <= len(nonce) <= 128 or any(ord(value) < 33 or ord(value) > 126 for value in nonce):
        raise ExternalSignatureError("external nonce has an invalid format")
    if (
        len(supplied_signature) != 64
        or supplied_signature.casefold() != supplied_signature
        or any(value not in "0123456789abcdef" for value in supplied_signature)
    ):
        raise ExternalSignatureError("external signature has an invalid format")

    payload = _signature_payload(app_id, timestamp, nonce, raw_body)
    current_secret = config.external_cooperation_app_secret.get_secret_value()
    previous_secret = config.external_cooperation_previous_app_secret.get_secret_value()
    # Always compare against the current secret. During a rotation window the
    # immediately previous secret is accepted for inbound requests only;
    # outbound callbacks continue to use the current secret.
    current_matches = hmac.compare_digest(
        hmac.new(current_secret.encode(), payload, hashlib.sha256).hexdigest(),
        supplied_signature,
    )
    previous_matches = False
    if previous_secret:
        previous_matches = hmac.compare_digest(
            hmac.new(previous_secret.encode(), payload, hashlib.sha256).hexdigest(),
            supplied_signature,
        )
    if not (current_matches or previous_matches):
        raise ExternalSignatureError("external signature mismatch")
    return ExternalHmacContext(
        app_id=app_id,
        timestamp=timestamp,
        nonce=nonce,
        signature=supplied_signature,
        body_sha256=hashlib.sha256(raw_body).hexdigest(),
    )


def parse_callback_url(
    value: str,
    *,
    allowed_hosts: Sequence[str] | frozenset[str],
    allow_http: bool = False,
) -> SplitResult:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ExternalCallbackUrlError("callback URL is invalid") from exc
    scheme = parsed.scheme.casefold()
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if scheme not in allowed_schemes:
        raise ExternalCallbackUrlError(
            "callback URL must use HTTPS"
            if not allow_http
            else "callback URL must use HTTP or HTTPS"
        )
    if not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ExternalCallbackUrlError("callback URL contains forbidden components")
    host = parsed.hostname.rstrip(".").casefold()
    authority = f"{host}:{port}" if port is not None else host
    allowlist = {item.strip().rstrip(".").casefold() for item in allowed_hosts if item.strip()}
    default_port = 443 if scheme == "https" else 80
    uses_default_port = port is None or port == default_port
    if authority not in allowlist and not (uses_default_port and host in allowlist):
        raise ExternalCallbackUrlError("callback URL host is not allowlisted")
    return parsed


async def validate_callback_target(
    value: str,
    *,
    settings: Settings | None = None,
    resolved_addresses: Sequence[str] | None = None,
) -> tuple[str, ...]:
    config = settings or get_settings()
    parsed = parse_callback_url(
        value,
        allowed_hosts=config.external_callback_host_allowlist,
        allow_http=config.external_callback_allow_http,
    )
    host = parsed.hostname
    assert host is not None
    port = parsed.port or (443 if parsed.scheme.casefold() == "https" else 80)
    addresses = tuple(resolved_addresses or ())
    if not addresses:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host,
                port,
                type=socket.SOCK_STREAM,
            )
        except OSError as exc:
            raise ExternalCallbackUrlError("callback URL DNS resolution failed") from exc
        addresses = tuple(sorted({str(info[4][0]) for info in infos}))
    if not addresses:
        raise ExternalCallbackUrlError("callback URL did not resolve to an address")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as exc:
            raise ExternalCallbackUrlError("callback URL resolved to an invalid address") from exc
        if not ip.is_global:
            raise ExternalCallbackUrlError("callback URL resolved to a non-public address")
    return addresses

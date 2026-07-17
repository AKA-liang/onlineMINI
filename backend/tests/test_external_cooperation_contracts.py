from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, TypeAdapter, ValidationError

from app.config import Settings
from app.enums import ExternalInboundEventType
from app.schemas.external import (
    ExternalCancelledEvent,
    ExternalClaimedEvent,
    ExternalCooperationEvent,
    ExternalWindowExtendedEvent,
)
from app.services.errors import Conflict
from app.services.external_callback_transport import deliver_callback
from app.services.external_cooperation import claim_request_nonce, process_external_event
from app.services.external_security import (
    ExternalCallbackUrlError,
    ExternalHmacContext,
    ExternalSignatureError,
    parse_callback_url,
    sign_external_body,
    validate_callback_target,
    verify_external_signature,
)
from app.services.idempotency import payload_hash

NOW_SECONDS = 1_784_000_000
SECRET = "test-external-secret-that-is-at-least-32-bytes"


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "external_cooperation_enabled": True,
        "external_cooperation_app_id": "partner-app",
        "external_cooperation_app_secret": SecretStr(SECRET),
        "external_callback_allowed_hosts": "callback.example.test",
    }
    values.update(overrides)
    return Settings(**values)


def _claimed_payload() -> dict[str, Any]:
    return {
        "eventId": "evt-claimed-1",
        "eventType": "CLAIMED",
        "externalActivityId": "ACT-20260714-1",
        "cooperationId": "10001",
        "kolId": "20001",
        "douyinAccount": "dyexample",
        "goodsId": "3827976174177484956",
        "verificationStartDate": "2026-07-14",
        "verificationEndDate": "2026-07-16",
        "timezone": "Asia/Shanghai",
        "claimedAt": "2026-07-14T10:00:00+08:00",
        "callbackUrl": "https://callback.example.test/result",
    }


def test_external_event_union_accepts_all_supported_event_types() -> None:
    adapter = TypeAdapter(ExternalCooperationEvent)
    claimed = adapter.validate_python(_claimed_payload())
    cancelled = adapter.validate_python(
        {
            "eventId": "evt-cancelled-1",
            "eventType": "CANCELLED",
            "externalActivityId": "ACT-20260714-1",
            "cooperationId": "10001",
            "kolId": "20001",
            "cancelledAt": "2026-07-14T12:00:00+08:00",
            "reason": "partner cancelled the cooperation",
        }
    )
    extended = adapter.validate_python(
        {
            "eventId": "evt-extended-1",
            "eventType": "WINDOW_EXTENDED",
            "externalActivityId": "ACT-20260714-1",
            "verificationEndDate": "2026-07-18",
            "extendedAt": "2026-07-14T12:30:00+08:00",
            "reason": "campaign was extended",
        }
    )

    assert isinstance(claimed, ExternalClaimedEvent)
    assert isinstance(cancelled, ExternalCancelledEvent)
    assert isinstance(extended, ExternalWindowExtendedEvent)
    assert claimed.event_type == ExternalInboundEventType.CLAIMED


def test_claimed_schema_accepts_http_for_environment_policy_validation() -> None:
    payload = _claimed_payload()
    payload["callbackUrl"] = "http://callback.example.test:7070/result"

    claimed = ExternalClaimedEvent.model_validate(payload)

    assert claimed.callback_url == "http://callback.example.test:7070/result"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("eventId", 123),
        ("externalActivityId", 123),
        ("cooperationId", 10001),
        ("kolId", 20001),
        ("goodsId", 3827976174177484956),
    ],
)
def test_external_ids_must_be_json_strings(field: str, value: object) -> None:
    payload = _claimed_payload()
    payload[field] = value
    with pytest.raises(ValidationError):
        TypeAdapter(ExternalCooperationEvent).validate_python(payload)


def test_unknown_external_event_type_is_rejected() -> None:
    payload = _claimed_payload()
    payload["eventType"] = "UPDATED"
    with pytest.raises(ValidationError):
        TypeAdapter(ExternalCooperationEvent).validate_python(payload)


def test_hmac_accepts_exact_body_and_rejects_tampering_and_expiry() -> None:
    settings = _settings()
    body = b'{"eventId":"evt-1"}'
    headers = sign_external_body(
        body,
        settings=settings,
        timestamp=NOW_SECONDS,
        nonce="nonce-valid-123",
    )

    context = verify_external_signature(
        headers,
        body,
        settings=settings,
        now_timestamp=NOW_SECONDS,
    )
    assert context.body_sha256 == hashlib.sha256(body).hexdigest()
    assert context.nonce == "nonce-valid-123"

    with pytest.raises(ExternalSignatureError, match="mismatch"):
        verify_external_signature(
            headers,
            body + b" ",
            settings=settings,
            now_timestamp=NOW_SECONDS,
        )
    with pytest.raises(ExternalSignatureError, match="allowed window"):
        verify_external_signature(
            headers,
            body,
            settings=settings,
            now_timestamp=NOW_SECONDS + settings.external_hmac_max_skew_seconds + 1,
        )


class _DuplicateNonceSession:
    async def execute(self, statement: object) -> SimpleNamespace:
        del statement
        return SimpleNamespace(rowcount=0)

    async def scalar(self, statement: object) -> None:
        del statement
        return None


@pytest.mark.asyncio
async def test_reused_nonce_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings()
    monkeypatch.setattr(
        "app.services.external_cooperation.get_settings",
        lambda: settings,
    )
    context = ExternalHmacContext(
        app_id="partner-app",
        timestamp=NOW_SECONDS,
        nonce="nonce-already-used",
        signature="a" * 64,
        body_sha256="b" * 64,
    )
    with pytest.raises(Conflict, match="nonce has already been used"):
        await claim_request_nonce(_DuplicateNonceSession(), context)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "value",
    [
        "http://callback.example.test/result",
        "https://not-allowlisted.example.test/result",
        "https://user:password@callback.example.test/result",
        "https://callback.example.test/result#fragment",
        "https://callback.example.test:8443/result",
    ],
)
def test_callback_url_rejects_unsafe_or_unapproved_targets(value: str) -> None:
    with pytest.raises(ExternalCallbackUrlError):
        parse_callback_url(value, allowed_hosts={"callback.example.test"})


def test_callback_url_allows_only_an_explicit_non_default_port() -> None:
    value = "https://callback.example.test:8443/result"

    parsed = parse_callback_url(value, allowed_hosts={"callback.example.test:8443"})

    assert parsed.port == 8443


def test_callback_url_allows_http_only_when_enabled_and_exactly_allowlisted() -> None:
    value = "http://callback.example.test:7070/result"

    parsed = parse_callback_url(
        value,
        allowed_hosts={"callback.example.test:7070"},
        allow_http=True,
    )

    assert parsed.scheme == "http"
    assert parsed.port == 7070

    with pytest.raises(ExternalCallbackUrlError, match="not allowlisted"):
        parse_callback_url(
            value,
            allowed_hosts={"callback.example.test"},
            allow_http=True,
        )


@pytest.mark.asyncio
async def test_http_callback_target_keeps_public_ip_ssrf_validation() -> None:
    settings = _settings(
        external_callback_allow_http=True,
        external_callback_allowed_hosts="callback.example.test:7070",
    )

    addresses = await validate_callback_target(
        "http://callback.example.test:7070/result",
        settings=settings,
        resolved_addresses=("93.184.216.34",),
    )

    assert addresses == ("93.184.216.34",)


@pytest.mark.asyncio
async def test_http_callback_delivery_works_only_in_explicit_test_mode() -> None:
    settings = _settings(
        environment="test",
        external_callback_allow_http=True,
        external_callback_allowed_hosts="callback.example.test:7070",
    )
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["signature"] = request.headers["X-JZSY-Sign"]
        return httpx.Response(200, json={"code": 0}, request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    ) as client:
        result = await deliver_callback(
            "http://callback.example.test:7070/result",
            {"eventId": "result-http-1"},
            settings=settings,
            client=client,
            resolved_addresses=("93.184.216.34",),
            request_timestamp=NOW_SECONDS,
            request_nonce="callback-http-nonce-123",
        )

    assert result.succeeded is True
    assert captured["url"] == "http://callback.example.test:7070/result"
    assert isinstance(captured["signature"], str)
    assert len(captured["signature"]) == 64


@pytest.mark.asyncio
async def test_callback_target_rejects_private_and_loopback_addresses() -> None:
    settings = _settings()
    for address in ("127.0.0.1", "10.1.2.3", "192.168.1.8", "::1"):
        with pytest.raises(ExternalCallbackUrlError, match="non-public"):
            await validate_callback_target(
                "https://callback.example.test/result",
                settings=settings,
                resolved_addresses=(address,),
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "response_json", "succeeded", "error_code"),
    [
        (200, {"code": 0}, True, None),
        (204, None, False, "CALLBACK_APPLICATION_ERROR"),
        (200, {"code": 1}, False, "CALLBACK_APPLICATION_ERROR"),
        (200, {"code": False}, False, "CALLBACK_APPLICATION_ERROR"),
        (200, {"code": 0.0}, False, "CALLBACK_APPLICATION_ERROR"),
        (302, {"code": 0}, False, "CALLBACK_HTTP_ERROR"),
        (500, {"code": 0}, False, "CALLBACK_HTTP_ERROR"),
    ],
)
async def test_callback_requires_both_2xx_and_code_zero(
    status_code: int,
    response_json: dict[str, object] | None,
    succeeded: bool,
    error_code: str | None,
) -> None:
    settings = _settings()

    def handler(request: httpx.Request) -> httpx.Response:
        if response_json is None:
            return httpx.Response(status_code, request=request)
        return httpx.Response(status_code, json=response_json, request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    ) as client:
        result = await deliver_callback(
            "https://callback.example.test/result",
            {"eventId": "result-1"},
            settings=settings,
            client=client,
            resolved_addresses=("93.184.216.34",),
            request_timestamp=NOW_SECONDS,
            request_nonce="callback-nonce-123",
        )

    assert result.succeeded is succeeded
    assert result.error_code == error_code


class _ExistingEventSession:
    def __init__(self, existing: SimpleNamespace) -> None:
        self.existing = existing

    async def scalar(self, statement: object) -> SimpleNamespace:
        del statement
        return self.existing

    async def execute(self, statement: object, parameters: object) -> None:
        del statement, parameters


@pytest.mark.asyncio
async def test_duplicate_event_is_idempotent_but_changed_body_conflicts() -> None:
    event = TypeAdapter(ExternalCooperationEvent).validate_python(_claimed_payload())
    nonce = SimpleNamespace(id="nonce-record-1")
    semantic_hash = payload_hash(event.model_dump(mode="json", by_alias=True))
    existing = SimpleNamespace(id="receipt-1", request_hash=semantic_hash)
    session = _ExistingEventSession(existing)
    context = ExternalHmacContext(
        app_id="partner-app",
        timestamp=NOW_SECONDS,
        nonce="nonce-new-request",
        signature="b" * 64,
        body_sha256="a" * 64,
    )

    returned, replay = await process_external_event(
        session,  # type: ignore[arg-type]
        event=event,
        context=context,
        nonce=nonce,  # type: ignore[arg-type]
    )
    assert returned is existing
    assert replay is True

    changed_payload = _claimed_payload()
    changed_payload["goodsId"] = "3790843536421814430"
    changed_event = TypeAdapter(ExternalCooperationEvent).validate_python(changed_payload)
    with pytest.raises(Conflict, match="eventId was already used"):
        await process_external_event(
            session,  # type: ignore[arg-type]
            event=changed_event,
            context=context,
            nonce=nonce,  # type: ignore[arg-type]
        )

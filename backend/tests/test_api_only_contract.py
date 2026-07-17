from __future__ import annotations

import hashlib
import hmac
import importlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from app.config import Settings
from app.enums import ExternalCallbackAttemptOutcome, ExternalCallbackStatus
from app.schemas.external import ExternalClaimedEvent
from app.schemas.ops import OpsCredentialCreate
from app.services.external_callback_transport import CallbackTransportResult
from app.services.external_cooperation import _business_request_hash
from app.services.external_results import finish_callback_attempt
from app.services.external_security import verify_external_signature

ROOT = Path(__file__).resolve().parents[2]


def _external_settings() -> Settings:
    return Settings(
        _env_file=None,
        external_cooperation_enabled=True,
        external_cooperation_app_id="partner-app",
        external_cooperation_app_secret=SecretStr(
            "current-secret-0123456789abcdef-0123456789"
        ),
        external_cooperation_previous_app_secret=SecretStr(
            "previous-secret-0123456789abcdef-01234567"
        ),
        external_callback_allowed_hosts="callback.example.test",
    )


def test_previous_hmac_secret_is_accepted_during_rotation() -> None:
    settings = _external_settings()
    raw = b'{"eventId":"evt-1"}'
    timestamp = 1_784_023_200
    nonce = "rotation-nonce"
    payload = f"partner-app\n{timestamp}\n{nonce}\n".encode() + raw
    signature = hmac.new(
        settings.external_cooperation_previous_app_secret.get_secret_value().encode(),
        payload,
        hashlib.sha256,
    ).hexdigest()
    context = verify_external_signature(
        {
            "X-JZSY-App-Id": "partner-app",
            "X-JZSY-Timestamp": str(timestamp),
            "X-JZSY-Nonce": nonce,
            "X-JZSY-Sign": signature,
        },
        raw,
        settings=settings,
        now_timestamp=timestamp,
    )
    assert context.app_id == "partner-app"


def test_published_hmac_vector_is_stable() -> None:
    raw = b'{"eventId":"evt-001","eventType":"CLAIMED"}'
    payload = b"partner-test\n1784023200\nfixed-nonce-20260714\n" + raw
    signature = hmac.new(
        b"test-secret-0123456789abcdef-0123456789",
        payload,
        hashlib.sha256,
    ).hexdigest()
    assert signature == "31fdc5c22559f01478ba15bc291b7f8b857348a22418ddce5a18f5e25a030d49"


def test_callback_retry_schedule_matches_partner_contract() -> None:
    settings = Settings(_env_file=None)
    assert settings.external_callback_retry_schedule == (
        30,
        120,
        600,
        1800,
        7200,
        21600,
        86400,
    )


def test_production_rejects_http_callback_compatibility_mode() -> None:
    with pytest.raises(ValueError, match="EXTERNAL_CALLBACK_ALLOW_HTTP is forbidden"):
        Settings(
            _env_file=None,
            environment="production",
            public_api_base_url="https://api.example.test",
            ops_api_base_url="https://ops.example.test",
            database_url=SecretStr(
                "postgresql+asyncpg://service:strong-password@postgres:5432/onlinemini"
            ),
            external_callback_allow_http=True,
        )


def test_prod_alias_cannot_bypass_http_callback_production_guard() -> None:
    with pytest.raises(ValueError, match="EXTERNAL_CALLBACK_ALLOW_HTTP is forbidden"):
        Settings(
            _env_file=None,
            environment=" prod ",
            public_api_base_url="https://api.example.test",
            ops_api_base_url="https://ops.example.test",
            database_url=SecretStr(
                "postgresql+asyncpg://service:strong-password@postgres:5432/onlinemini"
            ),
            external_callback_allow_http=True,
        )


class _CallbackAttemptSession:
    def __init__(self, delivery: SimpleNamespace, attempt: SimpleNamespace) -> None:
        self.delivery = delivery
        self.attempt = attempt

    async def get(
        self, model: type[object], object_id: str, *, with_for_update: bool
    ) -> SimpleNamespace:
        del model, with_for_update
        return self.delivery if object_id == "delivery-1" else self.attempt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cycle_attempt", "expected_delay"),
    [(1, 30), (2, 120), (3, 600), (4, 1800), (5, 7200), (6, 21600), (7, 86400)],
)
async def test_callback_failure_uses_published_retry_delays(
    monkeypatch: pytest.MonkeyPatch,
    cycle_attempt: int,
    expected_delay: int,
) -> None:
    fixed_now = datetime(2026, 7, 14, 8, tzinfo=UTC)
    delivery = SimpleNamespace(
        status=ExternalCallbackStatus.IN_FLIGHT,
        lease_owner="worker-1",
        attempt_count=cycle_attempt,
        cycle_attempt_count=cycle_attempt,
        max_attempts=8,
    )
    attempt = SimpleNamespace(attempt_number=cycle_attempt)
    session = _CallbackAttemptSession(delivery, attempt)
    monkeypatch.setattr("app.services.external_results.now_utc", lambda: fixed_now)
    monkeypatch.setattr(
        "app.services.external_results.get_settings", lambda: Settings(_env_file=None)
    )

    await finish_callback_attempt(
        session,  # type: ignore[arg-type]
        delivery_id="delivery-1",
        attempt_id="attempt-1",
        worker_id="worker-1",
        transport=CallbackTransportResult(
            succeeded=False,
            status_code=500,
            response_body="failure",
            error_code="CALLBACK_HTTP_ERROR",
            error_message="callback failed",
            duration_ms=12,
        ),
    )

    assert delivery.status == ExternalCallbackStatus.RETRY
    assert delivery.next_attempt_at == fixed_now + timedelta(seconds=expected_delay)
    assert attempt.outcome == ExternalCallbackAttemptOutcome.RETRYABLE_FAILURE


@pytest.mark.asyncio
async def test_callback_enters_dead_letter_after_last_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_now = datetime(2026, 7, 15, 8, tzinfo=UTC)
    delivery = SimpleNamespace(
        status=ExternalCallbackStatus.IN_FLIGHT,
        lease_owner="worker-1",
        attempt_count=8,
        cycle_attempt_count=8,
        max_attempts=8,
    )
    attempt = SimpleNamespace(attempt_number=8)
    session = _CallbackAttemptSession(delivery, attempt)
    monkeypatch.setattr("app.services.external_results.now_utc", lambda: fixed_now)

    await finish_callback_attempt(
        session,  # type: ignore[arg-type]
        delivery_id="delivery-1",
        attempt_id="attempt-1",
        worker_id="worker-1",
        transport=CallbackTransportResult(
            succeeded=False,
            status_code=None,
            response_body=None,
            error_code="CALLBACK_TIMEOUT",
            error_message="timeout",
            duration_ms=15_000,
        ),
    )

    assert delivery.status == ExternalCallbackStatus.DEAD
    assert delivery.dead_at == fixed_now
    assert attempt.outcome == ExternalCallbackAttemptOutcome.PERMANENT_FAILURE


def test_compatibility_duration_is_not_immutable_business_data() -> None:
    base = {
        "eventId": "evt-1",
        "eventType": "CLAIMED",
        "externalActivityId": "activity-1",
        "cooperationId": "cooperation-1",
        "kolId": "kol-1",
        "douyinAccount": "dy-account",
        "goodsId": "3827976174177484956",
        "verificationStartDate": "2026-07-14",
        "verificationEndDate": "2026-07-16",
        "timezone": "Asia/Shanghai",
        "claimedAt": datetime(2026, 7, 14, tzinfo=UTC).isoformat(),
        "callbackUrl": "https://callback.example.test/result",
    }
    one_day = ExternalClaimedEvent.model_validate({**base, "listenDurationDays": 1})
    ten_days = ExternalClaimedEvent.model_validate({**base, "listenDurationDays": 10})
    assert _business_request_hash(one_day) == _business_request_hash(ten_days)


def test_ops_credentials_accept_only_operations_scopes() -> None:
    value = OpsCredentialCreate.model_validate(
        {
            "name": "read-only",
            "scopes": ["ops:read"],
            "reason": "test issuance",
        }
    )
    assert value.scopes == ["ops:read"]


def test_public_and_private_route_surfaces_are_disjoint() -> None:
    from app.ops_main import app as ops_app
    from app.public_main import app as public_app

    public_paths = set(public_app.openapi()["paths"])
    ops_paths = set(ops_app.openapi()["paths"])
    assert "/api/v1/external/live-cooperations/events" in public_paths
    assert not any(path.startswith("/api/v1/ops") for path in public_paths)
    assert "/api/v1/ops/overview" in ops_paths
    assert not any(path.startswith("/api/v1/external") for path in ops_paths)


def test_public_openapi_declares_all_hmac_headers() -> None:
    from app.public_main import app

    operation = app.openapi()["paths"]["/api/v1/external/live-cooperations/events"]["post"]
    header_names = {
        parameter["name"] for parameter in operation["parameters"] if parameter["in"] == "header"
    }
    assert {
        "X-JZSY-App-Id",
        "X-JZSY-Timestamp",
        "X-JZSY-Nonce",
        "X-JZSY-Sign",
    } <= header_names
    assert set(app.openapi()["components"]["securitySchemes"]) == {
        "HmacAppId",
        "HmacTimestamp",
        "HmacNonce",
        "HmacSignature",
    }


def test_public_openapi_documents_operations_and_external_fields() -> None:
    from app.public_main import app

    schema = app.openapi()
    paths = schema["paths"]
    event_operation = paths["/api/v1/external/live-cooperations/events"]["post"]
    status_operation = paths[
        "/api/v1/external/live-cooperations/{cooperationId}/kols/{kolId}"
    ]["get"]
    assert event_operation["summary"]
    assert event_operation["description"]
    assert status_operation["summary"]
    assert status_operation["description"]
    assert all(parameter.get("description") for parameter in event_operation["parameters"])
    assert all(parameter.get("description") for parameter in status_operation["parameters"])

    components = schema["components"]["schemas"]
    public_models = {
        "ExternalClaimedEvent",
        "ExternalCancelledEvent",
        "ExternalWindowExtendedEvent",
        "ExternalEventReceipt",
        "ExternalCooperationTaskView",
        "ExternalCooperationResultView",
        "ExternalCallbackDeliveryView",
        "ExternalVerificationProgressView",
        "ExternalCooperationStatusResponse",
    }
    for model_name in public_models:
        properties = components[model_name]["properties"]
        assert properties, model_name
        undocumented = [
            field_name
            for field_name, field_schema in properties.items()
            if not field_schema.get("description")
        ]
        assert undocumented == [], f"{model_name} missing descriptions: {undocumented}"
    assert "progress" in components["ExternalCooperationStatusResponse"]["required"]


def test_versioned_openapi_files_match_runtime_and_are_api_only() -> None:
    from app.ops_main import app as ops_app
    from app.public_main import app as public_app

    public_schema = public_app.openapi()
    ops_schema = ops_app.openapi()
    published_public = json.loads(
        (ROOT / "docs" / "external-cooperation-v1.0.0.json").read_text(encoding="utf-8")
    )
    published_ops = json.loads(
        (ROOT / "docs" / "operations-v1.0.0.json").read_text(encoding="utf-8")
    )
    assert published_public == public_schema
    assert published_ops == ops_schema

    all_paths = set(public_schema["paths"]) | set(ops_schema["paths"])
    forbidden_fragments = {
        "/login",
        "/auth",
        "/activities",
        "/imports",
        "/android",
        "/devices",
        "/gateway",
        "/live-rooms",
        "/collection-jobs",
    }
    assert not any(
        fragment in path
        for path in all_paths
        for fragment in forbidden_fragments
    )


def test_every_periodic_task_is_registered_by_the_worker() -> None:
    from app.tasks.celery_app import celery_app

    for module in celery_app.conf.include:
        importlib.import_module(module)
    scheduled = {
        str(entry["task"]) for entry in celery_app.conf.beat_schedule.values()
    }

    assert scheduled <= set(celery_app.tasks)
    assert celery_app.conf.task_ignore_result is True

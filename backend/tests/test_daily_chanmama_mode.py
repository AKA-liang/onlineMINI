from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from app.config import Settings
from app.enums import HistoryScanStatus
from app.models import HistoryProductScan
from app.services import history as history_service
from app.tasks import history as history_tasks

NOW = datetime(2026, 7, 14, 10, 0, tzinfo=UTC)


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "chanmama_history_calls_enabled": True,
        "chanmama_username": "account",
        "chanmama_password": SecretStr("secret"),
        "daily_history_refresh_interval_minutes": 60,
        "daily_history_settlement_deadline_hours": 48,
        "daily_history_poll_hour_beijing": 9,
        "daily_history_poll_minute_beijing": 0,
        "chanmama_history_lease_seconds": 180,
    }
    values.update(overrides)
    return Settings(**values)


def test_daily_final_poll_is_end_plus_one_at_beijing_0900(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(history_service, "get_settings", lambda: _settings())
    activity = SimpleNamespace(end_at=NOW)

    assert history_service.daily_final_poll_at(activity) == datetime(
        2026, 7, 15, 1, 0, tzinfo=UTC
    )
    assert history_service.daily_settlement_deadline(activity) == NOW + timedelta(hours=48)


def test_negative_requires_complete_cumulative_date_coverage() -> None:
    complete = [
        (date(2026, 7, 1), date(2026, 7, 7)),
        (date(2026, 7, 5), date(2026, 7, 11)),
    ]
    with_gap = [
        (date(2026, 7, 1), date(2026, 7, 5)),
        (date(2026, 7, 7), date(2026, 7, 11)),
    ]

    assert history_service.covers_activity_window(
        complete,
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 11),
    )
    assert not history_service.covers_activity_window(
        with_gap,
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 11),
    )


class _ClaimSession:
    def __init__(self, scan: Any, influencer: Any) -> None:
        self.scan = scan
        self.influencer = influencer

    async def __aenter__(self) -> _ClaimSession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        del args

    def begin(self) -> _ClaimSession:
        return self

    async def get(self, model: type[Any], key: str, **kwargs: Any) -> Any:
        del key, kwargs
        return self.scan if model is HistoryProductScan else self.influencer


class _RecoverySession:
    def __init__(self, scan: Any) -> None:
        self.scan = scan

    async def __aenter__(self) -> _RecoverySession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        del args

    def begin(self) -> _RecoverySession:
        return self

    async def scalars(self, statement: Any) -> list[Any]:
        del statement
        return [self.scan]


async def test_duplicate_history_claim_is_fenced_and_uses_fixed_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(history_tasks, "get_settings", lambda: _settings())
    scan = SimpleNamespace(
        status=HistoryScanStatus.PENDING,
        available_at=NOW - timedelta(seconds=1),
        influencer_id="influencer-1",
        attempt_count=0,
        lease_generation=0,
        lease_owner=None,
        lease_token=None,
        lease_expires_at=None,
        started_at=None,
        last_error_code=None,
        last_error_message=None,
    )
    session = _ClaimSession(scan, SimpleNamespace(douyin_account="22930629294"))
    monkeypatch.setattr(history_tasks, "AsyncSessionFactory", lambda: session)
    monkeypatch.setattr(history_tasks, "now_utc", lambda: NOW)

    first = await history_tasks._claim_scan("scan-1", "worker-1")
    second = await history_tasks._claim_scan("scan-1", "worker-2")

    assert first is not None
    assert second is None
    assert scan.lease_generation == 1
    assert scan.lease_expires_at == NOW + timedelta(seconds=180)


def test_history_evidence_window_covers_beijing_natural_day() -> None:
    result = SimpleNamespace(start_date=date(2026, 7, 13), end_date=date(2026, 7, 13))
    lower, upper = history_tasks._evidence_bounds(result)
    assert lower == datetime(2026, 7, 12, 16, 0, tzinfo=UTC)
    assert upper == datetime(2026, 7, 13, 15, 59, 59, 999999, tzinfo=UTC)


async def test_expired_running_scan_is_recovered_and_old_token_is_fenced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(history_tasks, "get_settings", lambda: _settings())
    monkeypatch.setattr(history_tasks, "now_utc", lambda: NOW)
    scan = SimpleNamespace(
        id="scan-1",
        status=HistoryScanStatus.RUNNING,
        attempt_count=1,
        lease_owner="dead-worker",
        lease_token="old-token",
        lease_expires_at=NOW - timedelta(seconds=1),
        finished_at=None,
        last_error_code=None,
        last_error_message=None,
        is_complete=False,
        available_at=NOW,
    )
    monkeypatch.setattr(
        history_tasks, "AsyncSessionFactory", lambda: _RecoverySession(scan)
    )

    async def evaluated(session: Any, scan_id: str) -> int:
        del session
        assert scan_id == "scan-1"
        return 0

    monkeypatch.setattr(history_tasks, "evaluate_scan_consumers", evaluated)
    assert await history_tasks.recover_expired_history_scan_leases() == 1
    assert scan.status == HistoryScanStatus.RETRY
    assert scan.lease_owner is None
    assert scan.lease_token is None
    assert scan.last_error_code == "HISTORY_SCAN_LEASE_EXPIRED"

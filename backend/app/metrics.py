from __future__ import annotations

import time
from datetime import datetime

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import ExternalCallbackStatus, HistoryScanStatus
from app.models import ExternalCallbackDelivery, HistoryProductScan
from app.services.events import now_utc

HTTP_REQUESTS = Counter(
    "onlinemini_http_requests_total",
    "HTTP requests",
    ("method", "route", "status"),
)
HTTP_DURATION = Histogram(
    "onlinemini_http_request_duration_seconds",
    "HTTP request duration",
    ("method", "route"),
)
HISTORY_SCAN_BACKLOG = Gauge(
    "onlinemini_history_scan_backlog", "Schedulable Chanmama history scans"
)
HISTORY_SCAN_OLDEST_AGE = Gauge(
    "onlinemini_history_scan_oldest_seconds", "Age of the oldest schedulable history scan"
)
HISTORY_EXPIRED_LEASES = Gauge(
    "onlinemini_history_expired_leases", "Running history scans with an expired lease"
)
EXTERNAL_CALLBACK_BACKLOG = Gauge(
    "onlinemini_external_callback_backlog", "Callbacks waiting for delivery or retry"
)
CHANMAMA_ACCOUNT_RESULTS = Counter(
    "onlinemini_chanmama_account_results_total",
    "Chanmama account outcomes",
    ("account_id", "result"),
)
CHANMAMA_INCOMPLETE_SCANS = Counter(
    "onlinemini_chanmama_incomplete_scans_total",
    "Incomplete Chanmama scans by account and reason",
    ("account_id", "reason"),
)
CHANMAMA_ACCOUNT_STATE = Gauge(
    "onlinemini_chanmama_account_state",
    "Most recently observed account state (one-hot)",
    ("account_id", "state"),
)
CHANMAMA_ACCOUNT_LAST_SUCCESS = Gauge(
    "onlinemini_chanmama_account_last_success_timestamp_seconds",
    "Unix timestamp of the account's latest successful scan",
    ("account_id",),
)
CHANMAMA_ACCOUNT_COOLDOWN_REMAINING = Gauge(
    "onlinemini_chanmama_account_cooldown_seconds",
    "Seconds remaining in the account cooldown; AUTH_BLOCKED is reported by state",
    ("account_id",),
)
CHANMAMA_ACCOUNT_ENABLED = Gauge(
    "onlinemini_chanmama_account_enabled",
    "Whether a configured Chanmama account is enabled",
    ("account_id",),
)

_ACCOUNT_STATES = (
    "HEALTHY",
    "AUTH_ERROR",
    "AUTH_BLOCKED",
    "RATE_LIMITED",
    "TRANSIENT_ERROR",
    "DISABLED",
)


def record_chanmama_account_state(account_id: str, state: str) -> None:
    for candidate in _ACCOUNT_STATES:
        CHANMAMA_ACCOUNT_STATE.labels(account_id=account_id, state=candidate).set(
            int(candidate == state)
        )
    CHANMAMA_ACCOUNT_RESULTS.labels(account_id=account_id, result=state).inc()
    if state == "HEALTHY":
        CHANMAMA_ACCOUNT_LAST_SUCCESS.labels(account_id=account_id).set_to_current_time()


def record_chanmama_incomplete(account_id: str, reason: str) -> None:
    # Bound label cardinality to the provider's controlled warning prefix.
    normalized = reason.split(":", 1)[0][:64] or "UNKNOWN"
    CHANMAMA_INCOMPLETE_SCANS.labels(account_id=account_id, reason=normalized).inc()


async def refresh_chanmama_account_metrics() -> None:
    """Restore Redis-backed account health gauges on every metrics scrape."""

    # Local import avoids a module cycle: the provider records counters through
    # this module while requests are running.
    from app.providers.chanmama_history import ChanmamaHistoryProvider

    provider = ChanmamaHistoryProvider()
    try:
        snapshots = await provider.account_health()
    finally:
        await provider.aclose()
    measured_at = time.time()
    for snapshot in snapshots:
        account_id = str(snapshot.get("account_id") or "unknown")
        enabled = bool(snapshot.get("enabled", True))
        state = str(snapshot.get("state") or "TRANSIENT_ERROR")
        CHANMAMA_ACCOUNT_ENABLED.labels(account_id=account_id).set(int(enabled))
        for candidate in _ACCOUNT_STATES:
            CHANMAMA_ACCOUNT_STATE.labels(account_id=account_id, state=candidate).set(
                int(candidate == state)
            )
        try:
            cooldown_until = float(snapshot.get("cooldown_until") or 0)
        except (TypeError, ValueError):
            cooldown_until = 0
        CHANMAMA_ACCOUNT_COOLDOWN_REMAINING.labels(account_id=account_id).set(
            max(0, cooldown_until - measured_at)
        )
        last_success = snapshot.get("last_success_at")
        if isinstance(last_success, str) and last_success:
            try:
                CHANMAMA_ACCOUNT_LAST_SUCCESS.labels(account_id=account_id).set(
                    datetime.fromisoformat(last_success).timestamp()
                )
            except ValueError:
                pass


async def refresh_business_metrics(session: AsyncSession, stale_seconds: int | None = None) -> None:
    del stale_seconds
    now = now_utc()
    schedulable = (
        HistoryProductScan.status.in_((HistoryScanStatus.PENDING, HistoryScanStatus.RETRY)),
        HistoryProductScan.available_at <= now,
    )
    HISTORY_SCAN_BACKLOG.set(
        int(
            (
                await session.scalar(
                    select(func.count()).select_from(HistoryProductScan).where(*schedulable)
                )
            )
            or 0
        )
    )
    oldest = await session.scalar(
        select(func.min(HistoryProductScan.available_at)).where(*schedulable)
    )
    HISTORY_SCAN_OLDEST_AGE.set(max(0, (now - oldest).total_seconds()) if oldest else 0)
    HISTORY_EXPIRED_LEASES.set(
        int(
            (
                await session.scalar(
                    select(func.count())
                    .select_from(HistoryProductScan)
                    .where(
                        HistoryProductScan.status == HistoryScanStatus.RUNNING,
                        HistoryProductScan.lease_expires_at.is_not(None),
                        HistoryProductScan.lease_expires_at <= now,
                    )
                )
            )
            or 0
        )
    )
    EXTERNAL_CALLBACK_BACKLOG.set(
        int(
            (
                await session.scalar(
                    select(func.count())
                    .select_from(ExternalCallbackDelivery)
                    .where(
                        ExternalCallbackDelivery.status.in_(
                            (ExternalCallbackStatus.PENDING, ExternalCallbackStatus.RETRY)
                        )
                    )
                )
            )
            or 0
        )
    )


def observe_http(method: str, route: str, status: int, started: float) -> None:
    HTTP_REQUESTS.labels(method=method, route=route, status=str(status)).inc()
    HTTP_DURATION.labels(method=method, route=route).observe(time.perf_counter() - started)


def render_metrics() -> tuple[bytes, str]:
    return generate_latest(), CONTENT_TYPE_LATEST

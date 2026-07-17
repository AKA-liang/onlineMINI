# mypy: disable-error-code="untyped-decorator,no-any-return"
from __future__ import annotations

import hashlib
import random
import secrets
import socket
from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.config import get_settings
from app.database import AsyncSessionFactory
from app.enums import ActivityStatus, DataQuality, HistoryScanStatus, MemberStatus
from app.models import (
    Activity,
    ActivityMember,
    HistoryProductObservation,
    HistoryProductScan,
    HistoryProductScanPage,
    Influencer,
)
from app.providers.base import ProviderDisabledError
from app.providers.chanmama_history import (
    ChanmamaHistoryProvider,
    ChanmamaHistoryResult,
    HistoryFetchStatus,
)
from app.services.events import now_utc
from app.services.history import (
    daily_poll_ready,
    evaluate_scan_consumers,
    reconcile_expired_finished_daily_activity,
    reevaluate_legacy_recent_7d_consumers,
    request_activity_history_scans,
)
from app.tasks.celery_app import celery_app
from app.tasks.runtime import run_async

BEIJING = ZoneInfo("Asia/Shanghai")
RETRYABLE_RESULTS = {
    HistoryFetchStatus.AUTH_ERROR,
    HistoryFetchStatus.AUTH_BLOCKED,
    HistoryFetchStatus.RATE_LIMITED,
    HistoryFetchStatus.TRANSIENT_ERROR,
    HistoryFetchStatus.PARSE_ERROR,
    HistoryFetchStatus.PARTIAL,
    HistoryFetchStatus.NOT_COVERED,
}


def _evidence_bounds(result: ChanmamaHistoryResult) -> tuple[datetime, datetime]:
    lower = datetime.combine(result.start_date, time.min, tzinfo=BEIJING).astimezone(UTC)
    upper = (
        datetime.combine(result.end_date + timedelta(days=1), time.min, tzinfo=BEIJING)
        - timedelta(microseconds=1)
    ).astimezone(UTC)
    return lower, upper


async def _claim_scan(scan_id: str, owner: str) -> tuple[int, str, str] | None:
    settings = get_settings()
    async with AsyncSessionFactory() as session, session.begin():
        scan = await session.get(HistoryProductScan, scan_id, with_for_update=True)
        now = now_utc()
        if scan is None or scan.status not in {
            HistoryScanStatus.PENDING,
            HistoryScanStatus.RETRY,
        }:
            return None
        if scan.available_at > now:
            return None
        influencer = await session.get(Influencer, scan.influencer_id)
        if influencer is None:
            scan.status = HistoryScanStatus.FAILED
            scan.last_error_code = "INFLUENCER_MISSING"
            scan.finished_at = now
            return None
        token = secrets.token_hex(16)
        scan.status = HistoryScanStatus.RUNNING
        scan.attempt_count += 1
        scan.lease_generation += 1
        scan.lease_owner = owner
        scan.lease_token = token
        scan.lease_expires_at = now + timedelta(
            seconds=settings.chanmama_history_lease_seconds
        )
        scan.started_at = now
        scan.last_error_code = None
        scan.last_error_message = None
        return scan.lease_generation, token, influencer.douyin_account


async def _heartbeat_scan(
    scan_id: str,
    generation: int,
    token: str,
    page_number: int,
    account_id: str,
) -> bool:
    """Renew a scan lease after every successful page with fencing."""

    del page_number
    settings = get_settings()
    async with AsyncSessionFactory() as session, session.begin():
        scan = await session.get(HistoryProductScan, scan_id, with_for_update=True)
        if (
            scan is None
            or scan.status != HistoryScanStatus.RUNNING
            or scan.lease_generation != generation
            or not secrets.compare_digest(scan.lease_token or "", token)
        ):
            return False
        scan.account_id = account_id
        scan.lease_expires_at = now_utc() + timedelta(
            seconds=settings.chanmama_history_lease_seconds
        )
        return True


def _retry_delay_seconds(attempt_count: int, base_seconds: int) -> int:
    capped = min(3600, base_seconds * (2 ** max(attempt_count - 1, 0)))
    return max(1, int(capped + random.uniform(0, max(1, capped * 0.1))))


async def _persist_result(
    scan_id: str,
    generation: int,
    token: str,
    result: ChanmamaHistoryResult,
) -> bool:
    settings = get_settings()
    received = now_utc()
    async with AsyncSessionFactory() as session, session.begin():
        scan = await session.get(HistoryProductScan, scan_id, with_for_update=True)
        if (
            scan is None
            or scan.status != HistoryScanStatus.RUNNING
            or scan.lease_generation != generation
            or not secrets.compare_digest(scan.lease_token or "", token)
        ):
            return False
        if (
            result.start_date != scan.query_start_date
            or result.end_date != scan.query_end_date
        ):
            # Never credit coverage (or negative evidence) to a provider
            # response for a different date window.
            scan.finished_at = received
            scan.lease_owner = None
            scan.lease_token = None
            scan.lease_expires_at = None
            scan.is_complete = False
            scan.termination_reason = HistoryFetchStatus.PARSE_ERROR.value
            scan.last_error_code = "HISTORY_WINDOW_MISMATCH"
            scan.last_error_message = (
                f"requested {scan.query_start_date}..{scan.query_end_date}; "
                f"received {result.start_date}..{result.end_date}"
            )
            if scan.attempt_count < settings.chanmama_history_scan_max_attempts:
                scan.status = HistoryScanStatus.RETRY
                scan.available_at = received + timedelta(
                    seconds=_retry_delay_seconds(
                        scan.attempt_count,
                        settings.chanmama_history_retry_base_seconds,
                    )
                )
            else:
                scan.status = HistoryScanStatus.FAILED
            await evaluate_scan_consumers(session, scan.id)
            return False
        scan.author_id = result.author_id
        scan.account_id = result.account_id
        scan.expected_pages = result.declared_total_pages
        scan.pages_fetched = result.pages_fetched
        scan.records_fetched = len(result.products)
        scan.captured_at = result.collected_at
        scan.finished_at = received
        scan.lease_owner = None
        scan.lease_token = None
        scan.lease_expires_at = None

        grouped = defaultdict(list)
        for product in result.products:
            grouped[product.source_page].append(product)
        page_ids: dict[int, str] = {}
        for page_number in range(1, result.pages_fetched + 1):
            products = grouped.get(page_number, [])
            digest = hashlib.sha256(
                "\n".join(item.source_record_sha256 for item in products).encode()
            ).hexdigest()
            page = HistoryProductScanPage(
                scan_id=scan.id,
                attempt_generation=generation,
                page_number=page_number,
                record_count=len(products),
                reported_total_pages=result.declared_total_pages or result.pages_fetched,
                response_sha256=digest,
                captured_at=result.collected_at,
            )
            session.add(page)
            await session.flush()
            page_ids[page_number] = page.id

        lower, upper = _evidence_bounds(result)
        for product in result.products:
            page_id = page_ids.get(product.source_page)
            if page_id is None:
                continue
            observation = HistoryProductObservation(
                scan_id=scan.id,
                page_id=page_id,
                influencer_id=scan.influencer_id,
                source_observation_id=(
                    f"chanmama-history:{scan.id}:{generation}:"
                    f"{product.source_page}:{product.source_position}:"
                    f"{product.source_record_sha256}"
                ),
                product_id=product.douyin_product_id,
                title=product.product_name,
                product_url=product.product_url or product.product_short_url,
                image_url=product.product_image_url,
                shop_id=product.shop_id,
                shop_name=product.shop_name,
                provider_product_id=None,
                query_start_date=result.start_date,
                query_end_date=result.end_date,
                evidence_lower_at=lower,
                evidence_upper_at=upper,
                temporal_precision="WINDOW_ONLY",
                captured_at=result.collected_at,
                received_at=received,
                data_quality=(
                    DataQuality.GOOD
                    if result.status == HistoryFetchStatus.COMPLETE
                    else DataQuality.DEGRADED
                ),
                raw_summary={
                    "source": result.source,
                    "endpoint": result.endpoint,
                    "source_url_field": product.source_url_field,
                    "source_record_sha256": product.source_record_sha256,
                },
            )
            session.add(observation)

        scan.is_complete = result.status == HistoryFetchStatus.COMPLETE
        scan.termination_reason = result.status.value
        if result.status == HistoryFetchStatus.COMPLETE:
            scan.status = HistoryScanStatus.SUCCEEDED
            scan.complete_attempt_count += 1
        elif (
            result.status in RETRYABLE_RESULTS
            and scan.attempt_count < settings.chanmama_history_scan_max_attempts
        ):
            scan.status = HistoryScanStatus.RETRY
            scan.available_at = received + timedelta(
                seconds=_retry_delay_seconds(
                    scan.attempt_count,
                    settings.chanmama_history_retry_base_seconds,
                )
            )
            scan.last_error_code = result.status.value
        else:
            scan.status = (
                HistoryScanStatus.PARTIAL
                if result.products or result.status == HistoryFetchStatus.PARTIAL
                else HistoryScanStatus.FAILED
            )
            scan.last_error_code = result.status.value
        if result.warnings:
            scan.last_error_message = ";".join(result.warnings)[:2000]
        await session.flush()
        await evaluate_scan_consumers(session, scan.id)
    return True


async def _mark_unexpected_failure(scan_id: str, generation: int, token: str) -> None:
    settings = get_settings()
    async with AsyncSessionFactory() as session, session.begin():
        scan = await session.get(HistoryProductScan, scan_id, with_for_update=True)
        if (
            scan is None
            or scan.status != HistoryScanStatus.RUNNING
            or scan.lease_generation != generation
            or not secrets.compare_digest(scan.lease_token or "", token)
        ):
            return
        scan.lease_owner = None
        scan.lease_token = None
        scan.lease_expires_at = None
        scan.finished_at = now_utc()
        scan.last_error_code = "PROVIDER_EXECUTION_FAILED"
        scan.last_error_message = "history provider execution failed"
        if scan.attempt_count < settings.chanmama_history_scan_max_attempts:
            scan.status = HistoryScanStatus.RETRY
            scan.available_at = now_utc() + timedelta(
                seconds=_retry_delay_seconds(
                    scan.attempt_count,
                    settings.chanmama_history_retry_base_seconds,
                )
            )
        else:
            scan.status = HistoryScanStatus.FAILED
        await evaluate_scan_consumers(session, scan.id)


@celery_app.task(name="onlinemini.process_history_scan")
def process_history_scan_task(scan_id: str) -> bool:
    owner = f"{socket.gethostname()}:{process_history_scan_task.request.id}"[:255]

    async def work() -> bool:
        claimed = await _claim_scan(scan_id, owner)
        if claimed is None:
            return False
        generation, token, douyin_id = claimed
        async with AsyncSessionFactory() as session:
            scan = await session.get(HistoryProductScan, scan_id)
            if scan is None:
                return False
            start_date = scan.query_start_date
            end_date = scan.query_end_date
            preferred = scan.account_id
        provider = ChanmamaHistoryProvider()
        try:
            result = await provider.fetch(
                douyin_id,
                start_date,
                end_date,
                preferred_account_id=preferred,
                page_heartbeat=lambda page, account_id: _heartbeat_scan(
                    scan_id,
                    generation,
                    token,
                    page,
                    account_id,
                ),
            )
            return await _persist_result(scan_id, generation, token, result)
        except ProviderDisabledError:
            await _mark_unexpected_failure(scan_id, generation, token)
            return False
        except Exception:
            await _mark_unexpected_failure(scan_id, generation, token)
            return False
        finally:
            await provider.aclose()

    return bool(run_async(work()))


@celery_app.task(name="onlinemini.enqueue_history_scans")
def enqueue_history_scans_task() -> int:
    async def candidates() -> list[str]:
        settings = get_settings()
        if not settings.chanmama_history_calls_enabled:
            return []
        async with AsyncSessionFactory() as session:
            return list(
                await session.scalars(
                    select(HistoryProductScan.id)
                    .where(
                        HistoryProductScan.status.in_(
                            (HistoryScanStatus.PENDING, HistoryScanStatus.RETRY)
                        ),
                        HistoryProductScan.available_at <= now_utc(),
                    )
                    .order_by(HistoryProductScan.available_at, HistoryProductScan.created_at)
                    .limit(100)
                )
            )

    ids = run_async(candidates())
    for scan_id in ids:
        celery_app.send_task("onlinemini.process_history_scan", args=[scan_id])
    return len(ids)


async def recover_expired_history_scan_leases(*, limit: int = 100) -> int:
    """Fence crashed workers and make their expired scans schedulable again."""

    settings = get_settings()
    now = now_utc()
    async with AsyncSessionFactory() as session, session.begin():
        scans = list(
            await session.scalars(
                select(HistoryProductScan)
                .where(
                    HistoryProductScan.status == HistoryScanStatus.RUNNING,
                    HistoryProductScan.lease_expires_at.is_not(None),
                    HistoryProductScan.lease_expires_at <= now,
                )
                .order_by(HistoryProductScan.lease_expires_at)
                .with_for_update(skip_locked=True)
                .limit(limit)
            )
        )
        for scan in scans:
            scan.lease_owner = None
            scan.lease_token = None
            scan.lease_expires_at = None
            scan.finished_at = now
            scan.last_error_code = "HISTORY_SCAN_LEASE_EXPIRED"
            scan.last_error_message = "worker heartbeat expired; stale generation fenced"
            scan.is_complete = False
            if scan.attempt_count < settings.chanmama_history_scan_max_attempts:
                scan.status = HistoryScanStatus.RETRY
                scan.available_at = now
            else:
                scan.status = HistoryScanStatus.FAILED
            await evaluate_scan_consumers(session, scan.id)
        return len(scans)


@celery_app.task(name="onlinemini.recover_expired_history_scan_leases")
def recover_expired_history_scan_leases_task() -> int:
    return int(run_async(recover_expired_history_scan_leases()))


@celery_app.task(name="onlinemini.ensure_history_fallbacks")
def ensure_history_fallbacks_task() -> int:
    async def work() -> int:
        settings = get_settings()
        if not settings.chanmama_history_calls_enabled or not daily_poll_ready():
            return 0
        async with AsyncSessionFactory() as session, session.begin():
            activity_ids = list(
                await session.scalars(
                    select(Activity.id)
                    .join(ActivityMember, ActivityMember.activity_id == Activity.id)
                    .where(
                        Activity.status.in_(
                            (
                                ActivityStatus.ACTIVE,
                                ActivityStatus.SETTLING,
                                ActivityStatus.FINISHED,
                            )
                        ),
                        Activity.start_at <= now_utc(),
                        ActivityMember.status.in_(
                            (MemberStatus.PENDING, MemberStatus.VERIFYING)
                        ),
                    )
                    .distinct()
                )
            )
            count = 0
            for activity_id in activity_ids:
                count += len(
                    await request_activity_history_scans(
                        session,
                        activity_id,
                        include_recent_7d=False,
                        retry_incomplete=True,
                        page_size=settings.chanmama_history_page_size,
                    )
                )
                await reconcile_expired_finished_daily_activity(session, activity_id)
                await reevaluate_legacy_recent_7d_consumers(session, activity_id)
            return count

    return int(run_async(work()))

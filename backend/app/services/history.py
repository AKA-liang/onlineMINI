from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.enums import (
    ActivityStatus,
    DataQuality,
    HistoryConsumerStatus,
    HistoryScanScope,
    HistoryScanStatus,
    MemberStatus,
)
from app.models import (
    Activity,
    ActivityMember,
    HistoryProductObservation,
    HistoryProductScan,
    HistoryScanConsumer,
    Influencer,
    ManualAdjudication,
)
from app.services.errors import NotFound
from app.services.events import now_utc
from app.services.external_results import materialize_external_result

BEIJING = ZoneInfo("Asia/Shanghai")
TERMINAL_SCAN_STATES = {
    HistoryScanStatus.SUCCEEDED,
    HistoryScanStatus.PARTIAL,
    HistoryScanStatus.FAILED,
    HistoryScanStatus.CANCELLED,
}
ACTIONABLE_MEMBERS = {
    MemberStatus.PENDING,
    MemberStatus.VERIFYING,
    MemberStatus.NOT_COMPLETED,
    MemberStatus.UNRESOLVED,
}


def _scan_key(
    influencer_id: str, scope: HistoryScanScope, start_date: date, end_date: date
) -> str:
    return f"chanmama-history:{influencer_id}:{scope.value}:{start_date}:{end_date}"


def daily_history_ready_at(activity: Activity) -> datetime:
    return activity.end_at + timedelta(
        minutes=get_settings().daily_history_initial_delay_minutes
    )


def daily_negative_ready_at(activity: Activity) -> datetime:
    return activity.end_at + timedelta(
        hours=get_settings().daily_history_negative_delay_hours
    )


def daily_settlement_deadline(activity: Activity) -> datetime:
    return activity.end_at + timedelta(
        hours=get_settings().daily_history_settlement_deadline_hours
    )


def daily_no_match_is_final(scan: HistoryProductScan, activity: Activity) -> bool:
    """A negative requires two full scans and a full scan at/after end + 24h."""

    settings = get_settings()
    return bool(
        activity.status in {ActivityStatus.SETTLING, ActivityStatus.FINISHED}
        and scan.status == HistoryScanStatus.SUCCEEDED
        and scan.is_complete
        and scan.complete_attempt_count >= settings.daily_history_no_match_confirmations
        and scan.finished_at is not None
        and scan.finished_at >= daily_negative_ready_at(activity)
    )


async def _get_or_create_scan(
    session: AsyncSession,
    *,
    influencer_id: str,
    scope: HistoryScanScope,
    start_date: date,
    end_date: date,
    page_size: int,
    retry_incomplete: bool,
    retry_until: datetime | None = None,
    retry_interval: timedelta | None = None,
) -> HistoryProductScan:
    key = _scan_key(influencer_id, scope, start_date, end_date)
    scan = await session.scalar(
        select(HistoryProductScan).where(HistoryProductScan.dedupe_key == key).with_for_update()
    )
    if scan is None:
        scan = HistoryProductScan(
            dedupe_key=key,
            influencer_id=influencer_id,
            scope=scope,
            status=HistoryScanStatus.PENDING,
            query_start_date=start_date,
            query_end_date=end_date,
            page_size=page_size,
            pages_fetched=0,
            records_fetched=0,
            complete_attempt_count=0,
            is_complete=False,
            available_at=now_utc(),
            attempt_count=0,
            lease_generation=0,
            contract_version="chanmama-product-analysis-v1",
        )
        session.add(scan)
        await session.flush()
    elif retry_incomplete and scan.status in {
        HistoryScanStatus.PARTIAL,
        HistoryScanStatus.FAILED,
    }:
        now = now_utc()
        retry_due = (
            scan.finished_at is None
            or retry_interval is None
            or scan.finished_at + retry_interval <= now
        )
        if (retry_until is None or now < retry_until) and retry_due:
            scan.status = HistoryScanStatus.RETRY
            scan.available_at = now
            scan.is_complete = False
            scan.termination_reason = None
    return scan


async def request_activity_history_scans(
    session: AsyncSession,
    activity_id: str,
    *,
    include_recent_7d: bool = False,
    retry_incomplete: bool = True,
    page_size: int = 50,
) -> list[HistoryProductScan]:
    """Create/share the exact activity-date scan and schedule hourly refreshes."""

    del include_recent_7d  # API-only mode has one authoritative date-window scan.
    settings = get_settings()
    activity = await session.scalar(
        select(Activity).where(Activity.id == activity_id).with_for_update()
    )
    if activity is None:
        raise NotFound("activity not found")
    members = list(
        await session.scalars(
            select(ActivityMember).where(ActivityMember.activity_id == activity.id)
        )
    )
    start_date = activity.start_at.astimezone(BEIJING).date()
    end_date = activity.end_at.astimezone(BEIJING).date()
    scans: dict[str, HistoryProductScan] = {}
    for member in members:
        if member.status in {
            MemberStatus.COMPLETED,
            MemberStatus.CANCELLED,
            MemberStatus.EXEMPT,
        }:
            continue
        if member.status == MemberStatus.PENDING:
            member.status = MemberStatus.VERIFYING
        scan = await _get_or_create_scan(
            session,
            influencer_id=member.influencer_id,
            scope=HistoryScanScope.ACTIVITY_DATES,
            start_date=start_date,
            end_date=end_date,
            page_size=page_size,
            retry_incomplete=retry_incomplete,
            retry_until=daily_settlement_deadline(activity),
            retry_interval=timedelta(minutes=settings.daily_history_refresh_interval_minutes),
        )
        scans[scan.id] = scan
        consumer = await session.scalar(
            select(HistoryScanConsumer).where(
                HistoryScanConsumer.scan_id == scan.id,
                HistoryScanConsumer.activity_member_id == member.id,
            )
        )
        if consumer is None:
            session.add(
                HistoryScanConsumer(
                    scan_id=scan.id,
                    activity_id=activity.id,
                    activity_member_id=member.id,
                    target_product_id=activity.product_id,
                    status=HistoryConsumerStatus.WAITING,
                )
            )
    await session.flush()

    for scan in scans.values():
        if scan.status in TERMINAL_SCAN_STATES or scan.status == HistoryScanStatus.RETRY:
            await evaluate_scan_consumers(session, scan.id)

    if now_utc() < daily_settlement_deadline(activity):
        refresh_interval = timedelta(minutes=settings.daily_history_refresh_interval_minutes)
        for scan in scans.values():
            if scan.status != HistoryScanStatus.SUCCEEDED or scan.finished_at is None:
                continue
            waiting = int(
                (
                    await session.scalar(
                        select(func.count())
                        .select_from(HistoryScanConsumer)
                        .where(
                            HistoryScanConsumer.scan_id == scan.id,
                            HistoryScanConsumer.status == HistoryConsumerStatus.WAITING,
                        )
                    )
                )
                or 0
            )
            if waiting and scan.finished_at + refresh_interval <= now_utc():
                scan.status = HistoryScanStatus.RETRY
                scan.available_at = now_utc()
                scan.is_complete = False
                scan.termination_reason = None
    return list(scans.values())


async def _has_manual_decision(session: AsyncSession, member_id: str) -> bool:
    return bool(
        await session.scalar(
            select(func.count())
            .select_from(ManualAdjudication)
            .where(ManualAdjudication.activity_member_id == member_id)
        )
    )


async def evaluate_scan_consumers(session: AsyncSession, scan_id: str) -> int:
    scan = await session.get(HistoryProductScan, scan_id, with_for_update=True)
    if scan is None:
        raise NotFound("history scan not found")
    consumers = list(
        await session.scalars(
            select(HistoryScanConsumer)
            .where(HistoryScanConsumer.scan_id == scan.id)
            .with_for_update()
        )
    )
    changed = 0
    for consumer in consumers:
        previous = (consumer.status, consumer.reason, consumer.matched_observation_id)
        observation = await session.scalar(
            select(HistoryProductObservation)
            .where(
                HistoryProductObservation.scan_id == scan.id,
                HistoryProductObservation.product_id == consumer.target_product_id,
            )
            # Prefer an observation obtained by a complete pagination attempt.
            # An earlier partial hit remains valid positive evidence, but a
            # later complete hit is allowed to improve its data quality.
            .order_by(
                (HistoryProductObservation.data_quality == DataQuality.GOOD).desc(),
                HistoryProductObservation.captured_at.desc(),
            )
        )
        member = await session.get(
            ActivityMember, consumer.activity_member_id, with_for_update=True
        )
        activity = await session.get(Activity, consumer.activity_id)
        consumer.evaluated_at = now_utc()
        if member is None or activity is None:
            consumer.status = HistoryConsumerStatus.INCOMPLETE
            consumer.reason = "ACTIVITY_MEMBER_NOT_AVAILABLE"
        elif (
            scan.query_start_date != activity.start_at.astimezone(BEIJING).date()
            or scan.query_end_date != activity.end_at.astimezone(BEIJING).date()
        ) and observation is None:
            consumer.status = HistoryConsumerStatus.CANCELLED
            consumer.reason = "SUPERSEDED_BY_WINDOW_EXTENSION"
            consumer.matched_observation_id = None
        elif await _has_manual_decision(session, member.id):
            consumer.status = HistoryConsumerStatus.REVIEW_REQUIRED
            consumer.reason = "MANUAL_DECISION_EXISTS"
        elif observation is not None:
            consumer.matched_observation_id = observation.id
            consumer.status = HistoryConsumerStatus.MATCHED
            complete = observation.data_quality == DataQuality.GOOD
            consumer.reason = (
                "DAILY_TARGET_PRESENT_IN_COMPLETE_SCAN"
                if complete
                else "DAILY_TARGET_PRESENT_IN_INCOMPLETE_SCAN"
            )
            expected_quality = observation.data_quality
            expected_reason = f"CHANMAMA_DAILY_MATCH:{observation.id}"
            if member.status in ACTIONABLE_MEMBERS or (
                member.status == MemberStatus.COMPLETED
                and (
                    member.status_reason != expected_reason
                    or member.data_quality != expected_quality
                )
            ):
                member.status = MemberStatus.COMPLETED
                # Chanmama proves a date window, not an exact live instant.
                member.completed_at = None
                member.data_quality = expected_quality
                member.status_reason = expected_reason
                member.version += 1
                await materialize_external_result(session, member.id)
        elif scan.status == HistoryScanStatus.SUCCEEDED and scan.is_complete:
            consumer.matched_observation_id = None
            if daily_no_match_is_final(scan, activity):
                consumer.status = HistoryConsumerStatus.NO_MATCH
                consumer.reason = "TARGET_NOT_PRESENT_IN_CONFIRMED_DAILY_SCAN"
                if member.status in ACTIONABLE_MEMBERS:
                    changed_member = (
                        member.status != MemberStatus.NOT_COMPLETED
                        or member.status_reason != "CHANMAMA_DAILY_TARGET_NOT_PRESENT"
                        or member.data_quality != DataQuality.GOOD
                    )
                    member.status = MemberStatus.NOT_COMPLETED
                    member.completed_at = None
                    member.data_quality = DataQuality.GOOD
                    member.status_reason = "CHANMAMA_DAILY_TARGET_NOT_PRESENT"
                    if changed_member:
                        member.version += 1
                        await materialize_external_result(session, member.id)
            else:
                consumer.status = HistoryConsumerStatus.WAITING
                consumer.reason = "DAILY_NO_MATCH_AWAITING_REFRESH"
        elif scan.status in TERMINAL_SCAN_STATES:
            consumer.status = HistoryConsumerStatus.INCOMPLETE
            consumer.reason = "DAILY_HISTORY_SCAN_INCOMPLETE"
            if member.status in {MemberStatus.PENDING, MemberStatus.VERIFYING}:
                member.data_quality = DataQuality.DEGRADED
        else:
            consumer.status = HistoryConsumerStatus.WAITING
            consumer.reason = "DAILY_HISTORY_SCAN_PENDING"
            if scan.attempt_count and scan.last_error_code:
                member.data_quality = DataQuality.DEGRADED
        if previous != (consumer.status, consumer.reason, consumer.matched_observation_id):
            changed += 1
    return changed


async def reconcile_expired_finished_daily_activity(
    session: AsyncSession, activity_id: str
) -> int:
    """At end + 48h, unresolved coverage becomes an explicit UNRESOLVED result."""

    activity = await session.get(Activity, activity_id)
    if (
        activity is None
        or activity.status not in {ActivityStatus.SETTLING, ActivityStatus.FINISHED}
        or now_utc() < daily_settlement_deadline(activity)
    ):
        return 0
    members = list(
        await session.scalars(
            select(ActivityMember)
            .where(
                ActivityMember.activity_id == activity.id,
                ActivityMember.status.in_((MemberStatus.PENDING, MemberStatus.VERIFYING)),
            )
            .with_for_update()
        )
    )
    changed = 0
    for member in members:
        if await _has_manual_decision(session, member.id):
            continue
        consumer = await session.scalar(
            select(HistoryScanConsumer)
            .where(HistoryScanConsumer.activity_member_id == member.id)
            .order_by(HistoryScanConsumer.created_at.desc())
        )
        reason = "NO_COMPLETE_HISTORY_SCAN"
        if consumer is not None:
            scan = await session.get(HistoryProductScan, consumer.scan_id)
            if scan is not None and scan.last_error_code:
                reason = scan.last_error_code
            consumer.status = HistoryConsumerStatus.INCOMPLETE
            consumer.reason = f"DAILY_HISTORY_DEADLINE_EXPIRED:{reason}"
            consumer.evaluated_at = now_utc()
        member.status = MemberStatus.UNRESOLVED
        member.status_reason = f"CHANMAMA_DAILY_UNRESOLVED:{reason}"
        member.data_quality = DataQuality.DEGRADED
        member.version += 1
        await materialize_external_result(session, member.id)
        changed += 1
    return changed


async def reevaluate_legacy_recent_7d_consumers(
    session: AsyncSession, activity_id: str
) -> int:
    del session, activity_id
    return 0


async def list_activity_scans(
    session: AsyncSession, activity_id: str
) -> list[tuple[HistoryProductScan, Influencer, list[HistoryScanConsumer]]]:
    rows = (
        await session.execute(
            select(HistoryProductScan, Influencer)
            .join(Influencer, Influencer.id == HistoryProductScan.influencer_id)
            .join(HistoryScanConsumer, HistoryScanConsumer.scan_id == HistoryProductScan.id)
            .where(HistoryScanConsumer.activity_id == activity_id)
            .distinct()
            .order_by(HistoryProductScan.created_at.desc())
        )
    ).all()
    result = []
    for scan, influencer in rows:
        consumers = list(
            await session.scalars(
                select(HistoryScanConsumer).where(
                    HistoryScanConsumer.scan_id == scan.id,
                    HistoryScanConsumer.activity_id == activity_id,
                )
            )
        )
        result.append((scan, influencer, consumers))
    return result


async def list_activity_history_products(
    session: AsyncSession, activity_id: str, *, limit: int, offset: int
) -> tuple[list[tuple[HistoryProductObservation, Influencer]], int]:
    scan_ids = select(HistoryScanConsumer.scan_id).where(
        HistoryScanConsumer.activity_id == activity_id
    )
    base = (
        select(HistoryProductObservation, Influencer)
        .join(Influencer, Influencer.id == HistoryProductObservation.influencer_id)
        .where(HistoryProductObservation.scan_id.in_(scan_ids))
    )
    total = int((await session.scalar(select(func.count()).select_from(base.subquery()))) or 0)
    rows = (
        await session.execute(
            base.order_by(
                Influencer.douyin_account_normalized,
                HistoryProductObservation.product_id,
            )
            .limit(limit)
            .offset(offset)
        )
    ).tuples().all()
    return list(rows), total

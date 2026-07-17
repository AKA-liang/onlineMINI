from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal, cast
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.enums import (
    ActivityStatus,
    DataQuality,
    ExternalCooperationStatus,
    ExternalInboundEventStatus,
    ExternalInboundEventType,
    HistoryScanStatus,
    MemberStatus,
)
from app.models import (
    Activity,
    ActivityMember,
    HistoryProductScan,
    HistoryScanConsumer,
)
from app.models.base import new_uuid
from app.models.external import (
    ExternalActivityMapping,
    ExternalCallbackDelivery,
    ExternalCooperationResult,
    ExternalCooperationTask,
    ExternalInboundEvent,
    ExternalRequestNonce,
)
from app.schemas.activity import ActivityCreate, MemberAddItem, MembersAdd
from app.schemas.external import (
    ExternalCancelledEvent,
    ExternalClaimedEvent,
    ExternalCooperationEvent,
    ExternalEventReceipt,
    ExternalVerificationProgressView,
    ExternalWindowExtendedEvent,
)
from app.services.activities import (
    add_members,
    cancel_member,
    create_activity,
    extend_activity,
    publish_activity,
)
from app.services.errors import Conflict, NotFound, ServiceError
from app.services.events import ActorContext, add_audit, now_utc
from app.services.external_results import materialize_external_result
from app.services.external_security import (
    ExternalCallbackUrlError,
    ExternalHmacContext,
    parse_callback_url,
)
from app.services.history import (
    daily_final_poll_at,
    daily_poll_at,
    daily_poll_ready,
    daily_query_window,
    member_history_coverage,
    request_activity_history_scans,
)
from app.services.idempotency import payload_hash
from app.services.normalization import normalize_douyin_id, normalize_product_id

BEIJING = ZoneInfo("Asia/Shanghai")


def external_principal(app_id: str) -> ActorContext:
    return ActorContext(external_app_id=app_id)


def _date_window(start_date, end_date) -> tuple[datetime, datetime]:  # type: ignore[no-untyped-def]
    start = datetime.combine(start_date, time.min, tzinfo=BEIJING).astimezone(UTC)
    end = (
        datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=BEIJING)
        - timedelta(microseconds=1)
    ).astimezone(UTC)
    return start, end


def _business_request_hash(event: ExternalClaimedEvent) -> str:
    body = event.model_dump(mode="json", by_alias=True)
    body.pop("eventId", None)
    # Compatibility-only input. It has no effect on the authoritative natural-
    # day verification window and therefore must not create an immutable-data
    # conflict when an otherwise identical CLAIMED event is retried.
    body.pop("listenDurationDays", None)
    return payload_hash(body)


def _event_request_hash(event: ExternalCooperationEvent) -> str:
    """Hash validated content so JSON whitespace/key order do not affect idempotency."""

    return payload_hash(event.model_dump(mode="json", by_alias=True))


def _advisory_lock_key(value: str) -> int:
    return int.from_bytes(hashlib.sha256(value.encode()).digest()[:8], "big", signed=True)


async def _lock_external_event_scope(
    session: AsyncSession,
    *,
    app_id: str,
    event: ExternalCooperationEvent,
) -> None:
    """Serialize event IDs and activity creation without a process-local lock."""

    keys = {
        _advisory_lock_key(f"external:event:{app_id}:{event.event_id}"),
        _advisory_lock_key(
            f"external:activity:{app_id}:{event.external_activity_id}"
        ),
    }
    for key in sorted(keys):
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


async def claim_request_nonce(
    session: AsyncSession,
    context: ExternalHmacContext,
) -> ExternalRequestNonce:
    now = now_utc()
    await session.execute(
        delete(ExternalRequestNonce).where(
            ExternalRequestNonce.app_id == context.app_id,
            ExternalRequestNonce.nonce == context.nonce,
            ExternalRequestNonce.expires_at <= now,
        )
    )
    nonce_id = new_uuid()
    created_id = await session.scalar(
        insert(ExternalRequestNonce)
        .values(
            id=nonce_id,
            app_id=context.app_id,
            nonce=context.nonce,
            signature_timestamp=datetime.fromtimestamp(context.timestamp, tz=UTC),
            request_hash=context.body_sha256,
            created_at=now,
            expires_at=now
            + timedelta(seconds=get_settings().external_hmac_nonce_ttl_seconds),
        )
        .on_conflict_do_nothing(index_elements=["app_id", "nonce"])
        .returning(ExternalRequestNonce.id)
    )
    if created_id is None:
        raise Conflict("external nonce has already been used")
    record = await session.get(ExternalRequestNonce, created_id)
    if record is None:  # pragma: no cover - database invariant
        raise RuntimeError("external nonce insert disappeared")
    return record


async def purge_expired_nonces(session: AsyncSession) -> int:
    result = await session.execute(
        delete(ExternalRequestNonce).where(ExternalRequestNonce.expires_at <= now_utc())
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def _mapping(
    session: AsyncSession,
    *,
    app_id: str,
    external_activity_id: str,
    lock: bool = False,
) -> ExternalActivityMapping | None:
    statement = select(ExternalActivityMapping).where(
        ExternalActivityMapping.app_id == app_id,
        ExternalActivityMapping.external_activity_id == external_activity_id,
    )
    if lock:
        statement = statement.with_for_update()
    return cast(ExternalActivityMapping | None, await session.scalar(statement))


def _validate_mapping(mapping: ExternalActivityMapping, event: ExternalClaimedEvent) -> None:
    if (
        mapping.goods_id != event.goods_id
        or mapping.verification_start_date != event.verification_start_date
        or mapping.verification_end_date != event.verification_end_date
        or mapping.timezone != event.timezone
    ):
        raise Conflict(
            "externalActivityId was already registered with another product or date window"
        )


async def _record_event(
    session: AsyncSession,
    *,
    event: ExternalCooperationEvent,
    context: ExternalHmacContext,
    nonce: ExternalRequestNonce,
    mapping: ExternalActivityMapping | None,
    task: ExternalCooperationTask | None,
) -> ExternalInboundEvent:
    received_at = now_utc()
    record = ExternalInboundEvent(
        app_id=context.app_id,
        event_id=event.event_id,
        event_type=ExternalInboundEventType(event.event_type),
        status=ExternalInboundEventStatus.APPLIED,
        activity_mapping_id=mapping.id if mapping is not None else None,
        cooperation_task_id=task.id if task is not None else None,
        request_nonce_id=nonce.id,
        request_hash=context.body_sha256,
        raw_payload=event.model_dump(mode="json", by_alias=True),
        signature_timestamp=datetime.fromtimestamp(context.timestamp, tz=UTC),
        request_nonce=context.nonce,
        received_at=received_at,
        processed_at=received_at,
    )
    session.add(record)
    await session.flush()
    return record


async def _claim_event(
    session: AsyncSession,
    event: ExternalClaimedEvent,
    context: ExternalHmacContext,
) -> tuple[ExternalActivityMapping, ExternalCooperationTask]:
    try:
        settings = get_settings()
        parse_callback_url(
            event.callback_url,
            allowed_hosts=settings.external_callback_host_allowlist,
            allow_http=settings.external_callback_allow_http,
        )
        display, _normalized = normalize_douyin_id(event.douyin_account)
        goods_id = normalize_product_id(event.goods_id)
    except (ExternalCallbackUrlError, ValueError) as exc:
        raise ServiceError(str(exc)) from exc
    request_hash = _business_request_hash(event)
    existing = await session.scalar(
        select(ExternalCooperationTask)
        .where(
            ExternalCooperationTask.app_id == context.app_id,
            ExternalCooperationTask.cooperation_id == event.cooperation_id,
            ExternalCooperationTask.kol_id == event.kol_id,
        )
        .with_for_update()
    )
    if existing is not None:
        if existing.request_hash != request_hash:
            raise Conflict("cooperation task already exists with different immutable data")
        mapping = await session.get(ExternalActivityMapping, existing.activity_mapping_id)
        if mapping is None:  # pragma: no cover - database invariant
            raise RuntimeError("external activity mapping disappeared")
        return mapping, existing

    active_identity_conflict = await session.scalar(
        select(ExternalCooperationTask.id)
        .where(
            ExternalCooperationTask.app_id == context.app_id,
            ExternalCooperationTask.kol_id == event.kol_id,
            ExternalCooperationTask.douyin_account != display,
            ExternalCooperationTask.status.in_(
                (
                    ExternalCooperationStatus.RECEIVED,
                    ExternalCooperationStatus.VERIFYING,
                )
            ),
        )
        .limit(1)
    )
    if active_identity_conflict is not None:
        raise Conflict("kolId already has another active Douyin account")

    mapping = await _mapping(
        session,
        app_id=context.app_id,
        external_activity_id=event.external_activity_id,
        lock=True,
    )
    principal = external_principal(context.app_id)
    created_mapping = mapping is None
    if mapping is None:
        start_at, end_at = _date_window(
            event.verification_start_date,
            event.verification_end_date,
        )
        activity = await create_activity(
            session,
            ActivityCreate(
                name=f"外部活动 {event.external_activity_id}"[:200],
                product_id=goods_id,
                start_at=start_at,
                end_at=end_at,
            ),
            principal,
        )
        mapping = ExternalActivityMapping(
            app_id=context.app_id,
            external_activity_id=event.external_activity_id,
            activity_id=activity.id,
            goods_id=goods_id,
            verification_start_date=event.verification_start_date,
            verification_end_date=event.verification_end_date,
            timezone=event.timezone,
            version=1,
        )
        session.add(mapping)
        await session.flush()
    else:
        _validate_mapping(mapping, event)
        mapped_activity = await session.get(Activity, mapping.activity_id)
        if mapped_activity is None:  # pragma: no cover - database invariant
            raise RuntimeError("mapped activity disappeared")
        activity = mapped_activity

    created_members, existing_members = await add_members(
        session,
        activity.id,
        MembersAdd(members=[MemberAddItem(douyin_id=display)]),
        principal,
    )
    member = (created_members or existing_members)[0]
    linked_task = await session.scalar(
        select(ExternalCooperationTask.id).where(
            ExternalCooperationTask.activity_member_id == member.id
        )
    )
    if linked_task is not None:
        raise Conflict("this activity member is already linked to another cooperation task")
    task = ExternalCooperationTask(
        activity_mapping_id=mapping.id,
        activity_member_id=member.id,
        app_id=context.app_id,
        cooperation_id=event.cooperation_id,
        kol_id=event.kol_id,
        douyin_account=display,
        goods_id=goods_id,
        verification_start_date=event.verification_start_date,
        verification_end_date=event.verification_end_date,
        timezone=event.timezone,
        claimed_at=event.claimed_at,
        callback_url=event.callback_url,
        request_hash=request_hash,
        status=ExternalCooperationStatus.VERIFYING,
        current_result_version=0,
        version=1,
    )
    session.add(task)
    await session.flush()
    if created_mapping:
        await publish_activity(session, activity.id, principal)
    now = now_utc()
    settlement_deadline = activity.end_at + timedelta(
        hours=get_settings().daily_history_settlement_deadline_hours
    )
    if activity.status == ActivityStatus.FINISHED and now < settlement_deadline:
        # An activity may have finished early because every previously known
        # member was terminal. A late CLAIMED event is still valid until the
        # 48-hour deadline, so reopen the aggregate and let the normal
        # settlement coordinator close it again.
        activity.status = ActivityStatus.SETTLING
        activity.finished_at = None
        activity.settling_deadline_at = settlement_deadline
        activity.version += 1
        add_audit(
            session,
            actor=principal,
            action="activity.reopened_for_late_claim",
            resource_type="activity",
            resource_id=activity.id,
            after={"status": activity.status.value, "cooperation_task_id": task.id},
        )
    if now >= settlement_deadline:
        member.status = MemberStatus.UNRESOLVED
        member.data_quality = DataQuality.DEGRADED
        member.status_reason = "LATE_CLAIM_AFTER_SETTLEMENT_DEADLINE"
        member.version += 1
        await materialize_external_result(session, member.id)
    else:
        # A CLAIMED event immediately checks any historical complete days that
        # Chanmama can currently expose. If the window starts today there is no
        # queryable data yet, so this is a harmless no-op until tomorrow's poll.
        await request_activity_history_scans(
            session,
            activity.id,
            include_recent_7d=False,
            retry_incomplete=True,
            page_size=get_settings().chanmama_history_page_size,
        )
    return mapping, task


async def _cancel_event(
    session: AsyncSession,
    event: ExternalCancelledEvent,
    context: ExternalHmacContext,
) -> tuple[ExternalActivityMapping, ExternalCooperationTask]:
    task = await session.scalar(
        select(ExternalCooperationTask)
        .where(
            ExternalCooperationTask.app_id == context.app_id,
            ExternalCooperationTask.cooperation_id == event.cooperation_id,
            ExternalCooperationTask.kol_id == event.kol_id,
        )
        .with_for_update()
    )
    if task is None:
        raise NotFound("external cooperation task not found")
    mapping = await session.get(ExternalActivityMapping, task.activity_mapping_id)
    if mapping is None:  # pragma: no cover - database invariant
        raise RuntimeError("external activity mapping disappeared")
    if mapping.external_activity_id != event.external_activity_id:
        raise Conflict("externalActivityId does not match the cooperation task")
    if task.status == ExternalCooperationStatus.CANCELLED:
        return mapping, task
    if task.activity_member_id is None:
        raise Conflict("external cooperation task is not attached to a member")
    member = await session.get(ActivityMember, task.activity_member_id, with_for_update=True)
    if member is None:  # pragma: no cover - database invariant
        raise RuntimeError("external activity member disappeared")
    if member.status not in {MemberStatus.PENDING, MemberStatus.VERIFYING}:
        raise Conflict("a terminal cooperation task cannot be cancelled")
    await cancel_member(session, member.id, event.reason, external_principal(context.app_id))
    task.status = ExternalCooperationStatus.CANCELLED
    task.cancelled_at = event.cancelled_at
    task.cancellation_reason = event.reason
    task.version += 1
    await materialize_external_result(session, member.id)
    return mapping, task


async def _window_extended_event(
    session: AsyncSession,
    event: ExternalWindowExtendedEvent,
    context: ExternalHmacContext,
) -> tuple[ExternalActivityMapping, None]:
    mapping = await _mapping(
        session,
        app_id=context.app_id,
        external_activity_id=event.external_activity_id,
        lock=True,
    )
    if mapping is None:
        raise NotFound("external activity not found")
    if event.verification_end_date < mapping.verification_end_date:
        raise Conflict("verification window may only be extended")
    if event.verification_end_date == mapping.verification_end_date:
        return mapping, None
    tasks = list(
        await session.scalars(
            select(ExternalCooperationTask)
            .where(ExternalCooperationTask.activity_mapping_id == mapping.id)
            .with_for_update()
        )
    )
    if any(
        task.current_result_version > 0
        or task.status
        in {
            ExternalCooperationStatus.COMPLETED,
            ExternalCooperationStatus.NOT_COMPLETED,
            ExternalCooperationStatus.UNRESOLVED,
            ExternalCooperationStatus.CANCELLED,
        }
        for task in tasks
    ):
        raise Conflict("a verification window cannot be extended after a final result")
    _, end_at = _date_window(
        mapping.verification_start_date,
        event.verification_end_date,
    )
    await extend_activity(
        session,
        mapping.activity_id,
        end_at,
        event.reason,
        external_principal(context.app_id),
    )
    mapping.verification_end_date = event.verification_end_date
    mapping.version += 1
    # Previous rolling scans remain valid evidence for their covered dates.
    # Extending the end date only adds future dates to the required cumulative
    # coverage; it must never discard already collected complete intervals.
    for task in tasks:
        task.verification_end_date = event.verification_end_date
        task.window_extended_at = event.extended_at
        task.version += 1
    return mapping, None


async def process_external_event(
    session: AsyncSession,
    *,
    event: ExternalCooperationEvent,
    context: ExternalHmacContext,
    nonce: ExternalRequestNonce,
) -> tuple[ExternalInboundEvent, bool]:
    event_hash = _event_request_hash(event)
    await _lock_external_event_scope(session, app_id=context.app_id, event=event)
    existing = await session.scalar(
        select(ExternalInboundEvent)
        .where(
            ExternalInboundEvent.app_id == context.app_id,
            ExternalInboundEvent.event_id == event.event_id,
        )
        .with_for_update()
    )
    if existing is not None:
        if existing.request_hash != event_hash:
            raise Conflict("eventId was already used with another payload")
        return existing, True

    mapping: ExternalActivityMapping
    task: ExternalCooperationTask | None
    if isinstance(event, ExternalClaimedEvent):
        mapping, task = await _claim_event(session, event, context)
    elif isinstance(event, ExternalCancelledEvent):
        mapping, task = await _cancel_event(session, event, context)
    elif isinstance(event, ExternalWindowExtendedEvent):
        mapping, task = await _window_extended_event(session, event, context)
    else:  # pragma: no cover - discriminated-union guard
        raise ValueError("unsupported external event")
    record = await _record_event(
        session,
        event=event,
        context=context,
        nonce=nonce,
        mapping=mapping,
        task=task,
    )
    record.request_hash = event_hash
    return record, False


def event_receipt(event: ExternalInboundEvent) -> ExternalEventReceipt:
    return ExternalEventReceipt(
        receipt_id=event.id,
        event_id=event.event_id,
        event_type=event.event_type,
        status=event.status,
        cooperation_task_id=event.cooperation_task_id,
        accepted_at=event.received_at,
    )


async def get_external_task_status(
    session: AsyncSession,
    *,
    app_id: str,
    cooperation_id: str,
    kol_id: str,
) -> tuple[
    ExternalCooperationTask,
    ExternalActivityMapping,
    ExternalCooperationResult | None,
    ExternalCallbackDelivery | None,
]:
    task = await session.scalar(
        select(ExternalCooperationTask).where(
            ExternalCooperationTask.app_id == app_id,
            ExternalCooperationTask.cooperation_id == cooperation_id,
            ExternalCooperationTask.kol_id == kol_id,
        )
    )
    if task is None:
        raise NotFound("external cooperation task not found")
    mapping = await session.get(ExternalActivityMapping, task.activity_mapping_id)
    if mapping is None:  # pragma: no cover - database invariant
        raise RuntimeError("external activity mapping disappeared")
    result = await session.scalar(
        select(ExternalCooperationResult)
        .where(ExternalCooperationResult.cooperation_task_id == task.id)
        .order_by(ExternalCooperationResult.result_version.desc())
        .limit(1)
    )
    delivery = None
    if result is not None:
        delivery = await session.scalar(
            select(ExternalCallbackDelivery).where(
                ExternalCallbackDelivery.result_id == result.id
            )
        )
    return task, mapping, result, delivery


async def get_external_verification_progress(
    session: AsyncSession,
    *,
    task: ExternalCooperationTask,
    mapping: ExternalActivityMapping,
) -> ExternalVerificationProgressView:
    """Build an explainable, read-only snapshot of the daily polling chain."""

    activity = await session.get(Activity, mapping.activity_id)
    if activity is None:  # pragma: no cover - database invariant
        raise RuntimeError("mapped activity disappeared")
    now = now_utc()
    today = now.astimezone(BEIJING).date()
    window = daily_query_window(activity, poll_date=today)
    scans = list(
        await session.scalars(
            select(HistoryProductScan)
            .join(
                HistoryScanConsumer,
                HistoryScanConsumer.scan_id == HistoryProductScan.id,
            )
            .where(HistoryScanConsumer.activity_member_id == task.activity_member_id)
            .order_by(HistoryProductScan.created_at.desc(), HistoryProductScan.id.desc())
        )
    )
    coverage = (
        await member_history_coverage(session, task.activity_member_id, activity)
        if task.activity_member_id is not None
        else None
    )
    latest = scans[0] if scans else None
    current_scan = next(
        (
            scan
            for scan in scans
            if window is not None
            and scan.query_start_date == window[0]
            and scan.query_end_date == window[1]
        ),
        None,
    )
    terminal = task.status in {
        ExternalCooperationStatus.COMPLETED,
        ExternalCooperationStatus.NOT_COMPLETED,
        ExternalCooperationStatus.UNRESOLVED,
        ExternalCooperationStatus.CANCELLED,
    }
    phase: Literal[
        "WAITING_FOR_COMPLETE_DAY",
        "READY_TO_SCAN",
        "QUEUED",
        "SCANNING",
        "WAITING_NEXT_POLL",
        "TERMINAL",
    ]
    next_poll_at: datetime | None
    if terminal:
        phase = "TERMINAL"
        next_poll_at = None
    elif window is None:
        phase = "WAITING_FOR_COMPLETE_DAY"
        first_queryable_day = max(
            today + timedelta(days=1),
            task.verification_start_date + timedelta(days=1),
        )
        next_poll_at = daily_poll_at(first_queryable_day)
    elif current_scan is None:
        phase = "READY_TO_SCAN" if daily_poll_ready(now) else "WAITING_NEXT_POLL"
        next_poll_at = daily_poll_at(today)
    elif current_scan.status in {HistoryScanStatus.PENDING, HistoryScanStatus.RETRY}:
        phase = "QUEUED"
        next_poll_at = None
    elif current_scan.status == HistoryScanStatus.RUNNING:
        phase = "SCANNING"
        next_poll_at = None
    else:
        phase = "WAITING_NEXT_POLL"
        next_poll_at = daily_poll_at(today + timedelta(days=1))

    queryable_candidate = min(
        task.verification_end_date,
        today - timedelta(days=1),
    )
    queryable_through: date | None = (
        queryable_candidate
        if queryable_candidate >= task.verification_start_date
        else None
    )
    return ExternalVerificationProgressView(
        phase=phase,
        beijing_today=today,
        queryable_through_date=queryable_through,
        next_poll_at=next_poll_at,
        final_poll_at=daily_final_poll_at(activity),
        scan_count=len(scans),
        complete_scan_count=sum(
            1
            for scan in scans
            if scan.status == HistoryScanStatus.SUCCEEDED and scan.is_complete
        ),
        last_scan_status=latest.status if latest is not None else None,
        last_scan_query_start_date=(latest.query_start_date if latest is not None else None),
        last_scan_query_end_date=(latest.query_end_date if latest is not None else None),
        last_scan_started_at=latest.started_at if latest is not None else None,
        last_scan_finished_at=latest.finished_at if latest is not None else None,
        covered_start_date=(coverage.covered_start_date if coverage is not None else None),
        covered_end_date=(coverage.covered_end_date if coverage is not None else None),
        coverage_complete=coverage.is_complete if coverage is not None else False,
    )

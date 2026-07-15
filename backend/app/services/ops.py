from __future__ import annotations

import secrets
from datetime import datetime
from typing import Literal, cast
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.enums import (
    ExternalCallbackStatus,
    ExternalCooperationStatus,
    HistoryScanStatus,
)
from app.models import (
    ActivityMember,
    ApiCredential,
    ExternalActivityMapping,
    ExternalCallbackDelivery,
    ExternalCooperationResult,
    ExternalCooperationTask,
    HistoryProductScan,
    Influencer,
)
from app.providers.chanmama_history import ChanmamaHistoryProvider
from app.schemas.ops import (
    ChanmamaAccountHealth,
    ChanmamaAccountHealthList,
    CredentialStatus,
    OpsCallbackAttemptView,
    OpsCallbackDetail,
    OpsCallbackList,
    OpsCallbackView,
    OpsCredentialCreate,
    OpsCredentialIssued,
    OpsCredentialList,
    OpsCredentialView,
    OpsOverview,
    OpsProductView,
    OpsScanConsumerView,
    OpsScanDetail,
    OpsScanList,
    OpsScanPageView,
    OpsScanView,
    OpsTaskList,
    OpsTaskView,
)
from app.security import Principal, generate_api_token
from app.services.errors import Conflict, NotFound
from app.services.events import ActorContext, add_audit, now_utc

TASK_TERMINAL = {
    ExternalCooperationStatus.COMPLETED,
    ExternalCooperationStatus.NOT_COMPLETED,
    ExternalCooperationStatus.UNRESOLVED,
    ExternalCooperationStatus.CANCELLED,
}


def _actor(principal: Principal) -> ActorContext:
    return ActorContext(api_credential_id=principal.subject)


async def overview(session: AsyncSession) -> OpsOverview:
    task_counts: dict[ExternalCooperationStatus, int] = {
        value: int(count)
        for value, count in (
            await session.execute(
                select(ExternalCooperationTask.status, func.count()).group_by(
                    ExternalCooperationTask.status
                )
            )
        ).tuples()
    }
    scan_counts: dict[HistoryScanStatus, int] = {
        value: int(count)
        for value, count in (
            await session.execute(
                select(HistoryProductScan.status, func.count()).group_by(
                    HistoryProductScan.status
                )
            )
        ).tuples()
    }
    callback_counts: dict[ExternalCallbackStatus, int] = {
        value: int(count)
        for value, count in (
            await session.execute(
                select(ExternalCallbackDelivery.status, func.count()).group_by(
                    ExternalCallbackDelivery.status
                )
            )
        ).tuples()
    }
    tasks_total = sum(int(value) for value in task_counts.values())
    terminal = sum(int(task_counts.get(status, 0)) for status in TASK_TERMINAL)
    return OpsOverview(
        tasks_total=tasks_total,
        tasks_verifying=int(task_counts.get(ExternalCooperationStatus.RECEIVED, 0))
        + int(task_counts.get(ExternalCooperationStatus.VERIFYING, 0)),
        tasks_terminal=terminal,
        scans_pending=int(scan_counts.get(HistoryScanStatus.PENDING, 0))
        + int(scan_counts.get(HistoryScanStatus.RETRY, 0)),
        scans_running=int(scan_counts.get(HistoryScanStatus.RUNNING, 0)),
        scans_incomplete=int(scan_counts.get(HistoryScanStatus.PARTIAL, 0))
        + int(scan_counts.get(HistoryScanStatus.FAILED, 0)),
        callbacks_pending=int(callback_counts.get(ExternalCallbackStatus.PENDING, 0))
        + int(callback_counts.get(ExternalCallbackStatus.RETRY, 0))
        + int(callback_counts.get(ExternalCallbackStatus.IN_FLIGHT, 0)),
        callbacks_dead=int(callback_counts.get(ExternalCallbackStatus.DEAD, 0)),
        measured_at=now_utc(),
    )


def _task_view(
    task: ExternalCooperationTask,
    mapping: ExternalActivityMapping,
    member: ActivityMember | None,
    result: ExternalCooperationResult | None,
) -> OpsTaskView:
    return OpsTaskView(
        id=task.id,
        app_id=task.app_id,
        external_activity_id=mapping.external_activity_id,
        cooperation_id=task.cooperation_id,
        kol_id=task.kol_id,
        douyin_account=task.douyin_account,
        goods_id=task.goods_id,
        verification_start_date=task.verification_start_date,
        verification_end_date=task.verification_end_date,
        status=task.status,
        data_quality=member.data_quality if member is not None else None,
        result=result.result if result is not None else None,
        result_version=task.current_result_version,
        activity_id=mapping.activity_id,
        activity_member_id=task.activity_member_id,
        claimed_at=task.claimed_at,
        last_result_at=task.last_result_at,
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


async def list_tasks(
    session: AsyncSession,
    *,
    status: ExternalCooperationStatus | None,
    external_activity_id: str | None,
    limit: int,
    offset: int,
) -> OpsTaskList:
    filters = []
    if status is not None:
        filters.append(ExternalCooperationTask.status == status)
    if external_activity_id is not None:
        filters.append(ExternalActivityMapping.external_activity_id == external_activity_id)
    latest_result = (
        select(
            ExternalCooperationResult.cooperation_task_id,
            func.max(ExternalCooperationResult.result_version).label("version"),
        )
        .group_by(ExternalCooperationResult.cooperation_task_id)
        .subquery()
    )
    statement = (
        select(
            ExternalCooperationTask,
            ExternalActivityMapping,
            ActivityMember,
            ExternalCooperationResult,
        )
        .join(
            ExternalActivityMapping,
            ExternalActivityMapping.id == ExternalCooperationTask.activity_mapping_id,
        )
        .outerjoin(ActivityMember, ActivityMember.id == ExternalCooperationTask.activity_member_id)
        .outerjoin(
            latest_result,
            latest_result.c.cooperation_task_id == ExternalCooperationTask.id,
        )
        .outerjoin(
            ExternalCooperationResult,
            (ExternalCooperationResult.cooperation_task_id == ExternalCooperationTask.id)
            & (ExternalCooperationResult.result_version == latest_result.c.version),
        )
        .where(*filters)
    )
    rows = (
        await session.execute(
            statement.order_by(
                ExternalCooperationTask.created_at.desc(), ExternalCooperationTask.id.desc()
            )
            .limit(limit)
            .offset(offset)
        )
    ).all()
    total = int(
        (
            await session.scalar(
                select(func.count())
                .select_from(ExternalCooperationTask)
                .join(
                    ExternalActivityMapping,
                    ExternalActivityMapping.id == ExternalCooperationTask.activity_mapping_id,
                )
                .where(*filters)
            )
        )
        or 0
    )
    return OpsTaskList(
        items=[_task_view(task, mapping, member, result) for task, mapping, member, result in rows],
        total=total,
    )


async def get_task(session: AsyncSession, task_id: str) -> OpsTaskView:
    task = await session.get(ExternalCooperationTask, task_id)
    if task is None:
        raise NotFound("cooperation task not found")
    mapping = await session.get(ExternalActivityMapping, task.activity_mapping_id)
    if mapping is None:
        raise RuntimeError("external activity mapping disappeared")
    member = (
        await session.get(ActivityMember, task.activity_member_id)
        if task.activity_member_id is not None
        else None
    )
    latest = await session.scalar(
        select(ExternalCooperationResult)
        .where(ExternalCooperationResult.cooperation_task_id == task.id)
        .order_by(ExternalCooperationResult.result_version.desc())
        .limit(1)
    )
    return _task_view(task, mapping, member, latest)


def _scan_view(scan: HistoryProductScan, influencer: Influencer) -> OpsScanView:
    return OpsScanView(
        id=scan.id,
        influencer_id=scan.influencer_id,
        douyin_account=influencer.douyin_account,
        scope=scan.scope,
        status=scan.status,
        query_start_date=scan.query_start_date,
        query_end_date=scan.query_end_date,
        account_id=scan.account_id,
        expected_pages=scan.expected_pages,
        pages_fetched=scan.pages_fetched,
        records_fetched=scan.records_fetched,
        complete_attempt_count=scan.complete_attempt_count,
        is_complete=scan.is_complete,
        attempt_count=scan.attempt_count,
        available_at=scan.available_at,
        lease_generation=scan.lease_generation,
        lease_expires_at=scan.lease_expires_at,
        termination_reason=scan.termination_reason,
        last_error_code=scan.last_error_code,
        last_error_message=scan.last_error_message,
        captured_at=scan.captured_at,
        finished_at=scan.finished_at,
        consumers=[
            OpsScanConsumerView(
                id=value.id,
                activity_id=value.activity_id,
                activity_member_id=value.activity_member_id,
                target_product_id=value.target_product_id,
                status=value.status,
                matched_observation_id=value.matched_observation_id,
                reason=value.reason,
            )
            for value in scan.consumers
        ],
        created_at=scan.created_at,
        updated_at=scan.updated_at,
    )


async def list_scans(
    session: AsyncSession,
    *,
    status: HistoryScanStatus | None,
    influencer_id: str | None,
    limit: int,
    offset: int,
) -> OpsScanList:
    filters = []
    if status is not None:
        filters.append(HistoryProductScan.status == status)
    if influencer_id is not None:
        filters.append(HistoryProductScan.influencer_id == influencer_id)
    statement = (
        select(HistoryProductScan, Influencer)
        .join(Influencer, Influencer.id == HistoryProductScan.influencer_id)
        .options(selectinload(HistoryProductScan.consumers))
        .where(*filters)
    )
    rows = (
        await session.execute(
            statement.order_by(HistoryProductScan.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    total = int(
        (
            await session.scalar(
                select(func.count()).select_from(HistoryProductScan).where(*filters)
            )
        )
        or 0
    )
    return OpsScanList(
        items=[_scan_view(scan, influencer) for scan, influencer in rows], total=total
    )


async def get_scan(session: AsyncSession, scan_id: str) -> OpsScanDetail:
    row = (
        await session.execute(
            select(HistoryProductScan, Influencer)
            .join(Influencer, Influencer.id == HistoryProductScan.influencer_id)
            .options(
                selectinload(HistoryProductScan.consumers),
                selectinload(HistoryProductScan.pages),
                selectinload(HistoryProductScan.observations),
            )
            .where(HistoryProductScan.id == scan_id)
        )
    ).one_or_none()
    if row is None:
        raise NotFound("history scan not found")
    scan, influencer = row
    base = _scan_view(scan, influencer).model_dump()
    return OpsScanDetail(
        **base,
        pages=[
            OpsScanPageView.model_validate(value)
            for value in sorted(
                scan.pages,
                key=lambda item: (item.attempt_generation, item.page_number),
            )
        ],
        products=[
            OpsProductView.model_validate(value)
            for value in sorted(
                scan.observations, key=lambda item: (item.product_id, item.captured_at)
            )
        ],
    )


async def retry_scan(
    session: AsyncSession,
    *,
    scan_id: str,
    reason: str,
    principal: Principal,
) -> OpsScanDetail:
    scan = await session.scalar(
        select(HistoryProductScan)
        .where(HistoryProductScan.id == scan_id)
        .with_for_update()
    )
    if scan is None:
        raise NotFound("history scan not found")
    now = now_utc()
    if scan.status == HistoryScanStatus.RUNNING and (
        scan.lease_expires_at is None or scan.lease_expires_at > now
    ):
        raise Conflict("an active scan lease cannot be retried")
    if scan.status == HistoryScanStatus.SUCCEEDED and scan.is_complete:
        raise Conflict("a complete successful scan does not need a retry")
    before = scan.status.value
    scan.status = HistoryScanStatus.RETRY
    scan.available_at = now
    scan.lease_owner = None
    scan.lease_token = None
    scan.lease_expires_at = None
    scan.lease_generation += 1
    scan.finished_at = None
    scan.last_error_code = None
    scan.last_error_message = None
    add_audit(
        session,
        actor=_actor(principal),
        action="history.scan_retry_requested",
        resource_type="history_product_scan",
        resource_id=scan.id,
        before={"status": before},
        after={"status": scan.status.value},
        reason=reason,
    )
    await session.flush()
    return await get_scan(session, scan.id)


def _callback_view(
    delivery: ExternalCallbackDelivery, result: ExternalCooperationResult
) -> OpsCallbackView:
    parsed = urlsplit(delivery.callback_url)
    return OpsCallbackView(
        id=delivery.id,
        cooperation_task_id=delivery.cooperation_task_id,
        result_id=delivery.result_id,
        event_id=delivery.event_id,
        result_version=result.result_version,
        status=delivery.status,
        callback_host=parsed.hostname or "",
        attempt_count=delivery.attempt_count,
        cycle_attempt_count=delivery.cycle_attempt_count,
        max_attempts=delivery.max_attempts,
        next_attempt_at=delivery.next_attempt_at,
        last_attempt_at=delivery.last_attempt_at,
        last_http_status=delivery.last_http_status,
        last_error_type=delivery.last_error_type,
        last_error=delivery.last_error,
        delivered_at=delivery.delivered_at,
        dead_at=delivery.dead_at,
        manual_replay_count=delivery.manual_replay_count,
        created_at=delivery.created_at,
        updated_at=delivery.updated_at,
    )


async def list_callbacks(
    session: AsyncSession,
    *,
    status: ExternalCallbackStatus | None,
    limit: int,
    offset: int,
) -> OpsCallbackList:
    filters = [] if status is None else [ExternalCallbackDelivery.status == status]
    rows = (
        await session.execute(
            select(ExternalCallbackDelivery, ExternalCooperationResult)
            .join(
                ExternalCooperationResult,
                ExternalCooperationResult.id == ExternalCallbackDelivery.result_id,
            )
            .where(*filters)
            .order_by(ExternalCallbackDelivery.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    total = int(
        (
            await session.scalar(
                select(func.count()).select_from(ExternalCallbackDelivery).where(*filters)
            )
        )
        or 0
    )
    return OpsCallbackList(
        items=[_callback_view(delivery, result) for delivery, result in rows], total=total
    )


async def get_callback(session: AsyncSession, delivery_id: str) -> OpsCallbackDetail:
    row = (
        await session.execute(
            select(ExternalCallbackDelivery, ExternalCooperationResult)
            .join(
                ExternalCooperationResult,
                ExternalCooperationResult.id == ExternalCallbackDelivery.result_id,
            )
            .options(selectinload(ExternalCallbackDelivery.attempts))
            .where(ExternalCallbackDelivery.id == delivery_id)
        )
    ).one_or_none()
    if row is None:
        raise NotFound("external callback delivery not found")
    delivery, result = row
    return OpsCallbackDetail(
        **_callback_view(delivery, result).model_dump(),
        payload=dict(delivery.payload),
        attempts=[OpsCallbackAttemptView.model_validate(value) for value in delivery.attempts],
    )


async def replay_callback(
    session: AsyncSession,
    *,
    delivery_id: str,
    reason: str,
    principal: Principal,
) -> OpsCallbackDetail:
    delivery = await session.get(ExternalCallbackDelivery, delivery_id, with_for_update=True)
    if delivery is None:
        raise NotFound("external callback delivery not found")
    if delivery.status != ExternalCallbackStatus.DEAD:
        raise Conflict("only a dead callback delivery can be replayed")
    result = await session.get(ExternalCooperationResult, delivery.result_id)
    if result is None:
        raise RuntimeError("callback result disappeared")
    latest_version = await session.scalar(
        select(func.max(ExternalCooperationResult.result_version)).where(
            ExternalCooperationResult.cooperation_task_id == delivery.cooperation_task_id
        )
    )
    if int(latest_version or 0) != result.result_version:
        raise Conflict("an obsolete result callback cannot be replayed")
    now = now_utc()
    delivery.status = ExternalCallbackStatus.PENDING
    delivery.cycle_attempt_count = 0
    delivery.max_attempts = len(get_settings().external_callback_retry_schedule) + 1
    delivery.next_attempt_at = now
    delivery.lease_owner = None
    delivery.lease_expires_at = None
    delivery.dead_at = None
    delivery.manual_replay_count += 1
    delivery.last_replayed_at = now
    if hasattr(delivery, "last_replayed_by_api_credential_id"):
        delivery.last_replayed_by_api_credential_id = principal.subject
    add_audit(
        session,
        actor=_actor(principal),
        action="external.callback_replayed",
        resource_type="external_callback_delivery",
        resource_id=delivery.id,
        before={"status": ExternalCallbackStatus.DEAD.value},
        after={"status": delivery.status.value},
        reason=reason,
    )
    await session.flush()
    return await get_callback(session, delivery.id)


def credential_status(value: ApiCredential, now: datetime | None = None) -> CredentialStatus:
    measured_at = now or now_utc()
    if value.revoked_at is not None:
        return "REVOKED"
    if value.expires_at is not None and value.expires_at <= measured_at:
        return "EXPIRED"
    return "ACTIVE"


def credential_view(value: ApiCredential) -> OpsCredentialView:
    return OpsCredentialView(
        id=value.id,
        name=value.name,
        key_prefix=value.key_prefix,
        scopes=list(value.scopes),
        status=credential_status(value),
        expires_at=value.expires_at,
        last_used_at=value.last_used_at,
        revoked_at=value.revoked_at,
        revoked_reason=value.revoked_reason,
        created_at=value.created_at,
        updated_at=value.updated_at,
    )


async def _new_prefix(session: AsyncSession) -> str:
    for _ in range(8):
        prefix = f"om_{secrets.token_urlsafe(9)}"[:20]
        if not await session.scalar(
            select(ApiCredential.id).where(ApiCredential.key_prefix == prefix)
        ):
            return prefix
    raise Conflict("could not allocate a unique credential prefix")


async def issue_credential(
    session: AsyncSession, payload: OpsCredentialCreate, principal: Principal
) -> OpsCredentialIssued:
    prefix = await _new_prefix(session)
    token, secret_hash = generate_api_token(prefix)
    credential = ApiCredential(
        name=payload.name,
        key_prefix=prefix,
        secret_hash=secret_hash,
        scopes=payload.scopes,
        expires_at=payload.expires_at,
    )
    session.add(credential)
    await session.flush()
    add_audit(
        session,
        actor=_actor(principal),
        action="ops.credential_issued",
        resource_type="api_credential",
        resource_id=credential.id,
        after={"name": credential.name, "scopes": credential.scopes},
        reason=payload.reason,
    )
    view = credential_view(credential)
    return OpsCredentialIssued(
        **view.model_dump(),
        api_token=token,
        token_returned=True,
        message="Store this token now; it will not be returned again.",
    )


async def list_credentials(
    session: AsyncSession, *, include_revoked: bool, limit: int, offset: int
) -> OpsCredentialList:
    filters = [] if include_revoked else [ApiCredential.revoked_at.is_(None)]
    values = list(
        await session.scalars(
            select(ApiCredential)
            .where(*filters)
            .order_by(ApiCredential.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    total = int(
        (
            await session.scalar(
                select(func.count()).select_from(ApiCredential).where(*filters)
            )
        )
        or 0
    )
    return OpsCredentialList(items=[credential_view(value) for value in values], total=total)


async def revoke_credential(
    session: AsyncSession,
    *,
    credential_id: str,
    reason: str,
    principal: Principal,
) -> OpsCredentialView:
    if credential_id == principal.subject:
        raise Conflict("the credential authenticating this request cannot revoke itself")
    value = await session.get(ApiCredential, credential_id, with_for_update=True)
    if value is None:
        raise NotFound("API credential not found")
    if value.revoked_at is not None:
        raise Conflict("API credential is already revoked")
    value.revoked_at = now_utc()
    value.revoked_reason = reason
    add_audit(
        session,
        actor=_actor(principal),
        action="ops.credential_revoked",
        resource_type="api_credential",
        resource_id=value.id,
        before={"revokedAt": None},
        after={"revokedAt": value.revoked_at.isoformat()},
        reason=reason,
    )
    return credential_view(value)


async def chanmama_account_health() -> ChanmamaAccountHealthList:
    provider = ChanmamaHistoryProvider()
    items: list[ChanmamaAccountHealth] = []
    try:
        for snapshot in await provider.account_health():
            state = str(snapshot.get("state") or "UNKNOWN")
            enabled = bool(snapshot.get("enabled", True))
            if not enabled:
                status = "UNKNOWN"
            elif state == "AUTH_BLOCKED":
                status = "AUTH_BLOCKED"
            elif state != "HEALTHY":
                status = "COOLDOWN"
            else:
                status = "HEALTHY"
            cooldown_until = float(snapshot.get("cooldown_until") or 0)
            remaining = max(0, int(cooldown_until - now_utc().timestamp()))
            items.append(
                ChanmamaAccountHealth(
                    account_id=str(snapshot["account_id"]),
                    enabled=enabled,
                    credential_version=str(snapshot.get("credential_version") or "1"),
                    status=cast(
                        Literal["HEALTHY", "COOLDOWN", "AUTH_BLOCKED", "UNKNOWN"],
                        status,
                    ),
                    cooldown_reason=state if state != "HEALTHY" else None,
                    cooldown_seconds_remaining=remaining or None,
                    max_qps=float(snapshot.get("max_qps") or 0),
                    max_concurrency=int(snapshot.get("max_concurrency") or 0),
                    auth_error_count=int(snapshot.get("auth_error_count") or 0),
                    auth_blocked_count=int(snapshot.get("auth_blocked_count") or 0),
                    rate_limited_count=int(snapshot.get("rate_limited_count") or 0),
                    transient_error_count=int(snapshot.get("transient_error_count") or 0),
                    last_success_at=snapshot.get("last_success_at"),
                    last_failure_at=snapshot.get("last_failure_at"),
                    health_store_error=bool(snapshot.get("health_store_error", False)),
                )
            )
    finally:
        await provider.aclose()
    return ChanmamaAccountHealthList(items=items, total=len(items))

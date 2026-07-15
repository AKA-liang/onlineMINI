from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.config import get_settings
from app.enums import (
    AdjudicationDecision,
    ExternalCallbackAttemptOutcome,
    ExternalCallbackAttemptTrigger,
    ExternalCallbackStatus,
    ExternalCooperationStatus,
    ExternalResult,
    ExternalResultEventType,
    HistoryConsumerStatus,
    MemberStatus,
)
from app.models import ActivityMember, HistoryProductObservation, HistoryScanConsumer
from app.models.base import new_uuid
from app.models.external import (
    ExternalActivityMapping,
    ExternalCallbackAttempt,
    ExternalCallbackDelivery,
    ExternalCooperationResult,
    ExternalCooperationTask,
)
from app.models.ops import ManualAdjudication
from app.schemas.external import ExternalResultPayload
from app.services.errors import Conflict, NotFound
from app.services.events import now_utc
from app.services.external_callback_transport import CallbackTransportResult

BEIJING = ZoneInfo("Asia/Shanghai")
MEMBER_TERMINAL = {
    MemberStatus.COMPLETED,
    MemberStatus.NOT_COMPLETED,
    MemberStatus.UNRESOLVED,
    MemberStatus.CANCELLED,
    MemberStatus.EXEMPT,
}


def _external_result(member_status: MemberStatus) -> ExternalResult:
    return {
        MemberStatus.COMPLETED: ExternalResult.COMPLETED,
        MemberStatus.NOT_COMPLETED: ExternalResult.NOT_COMPLETED,
        MemberStatus.UNRESOLVED: ExternalResult.UNRESOLVED,
        MemberStatus.CANCELLED: ExternalResult.CANCELLED,
        # The partner protocol has no EXEMPT outcome. A manual exemption closes
        # delivery obligations, so it is explicitly represented as CANCELLED.
        MemberStatus.EXEMPT: ExternalResult.CANCELLED,
    }[member_status]


def _task_status(result: ExternalResult) -> ExternalCooperationStatus:
    return ExternalCooperationStatus(result.value)


async def _latest_adjudication(
    session: AsyncSession, member_id: str
) -> ManualAdjudication | None:
    return cast(
        ManualAdjudication | None,
        await session.scalar(
            select(ManualAdjudication)
            .where(ManualAdjudication.activity_member_id == member_id)
            .order_by(ManualAdjudication.created_at.desc(), ManualAdjudication.id.desc())
            .limit(1)
        ),
    )


async def _matched_history_observation(
    session: AsyncSession, member_id: str
) -> HistoryProductObservation | None:
    return cast(
        HistoryProductObservation | None,
        await session.scalar(
            select(HistoryProductObservation)
            .join(
                HistoryScanConsumer,
                HistoryScanConsumer.matched_observation_id
                == HistoryProductObservation.id,
            )
            .where(
                HistoryScanConsumer.activity_member_id == member_id,
                HistoryScanConsumer.status == HistoryConsumerStatus.MATCHED,
            )
            .order_by(
                HistoryProductObservation.captured_at.desc(),
                HistoryProductObservation.id.desc(),
            )
            .limit(1)
        ),
    )


def _reason_code(
    member: ActivityMember,
    adjudication: ManualAdjudication | None,
) -> str:
    if adjudication is not None:
        return {
            AdjudicationDecision.COMPLETED: "MANUAL_COMPLETED",
            AdjudicationDecision.NOT_COMPLETED: "MANUAL_NOT_COMPLETED",
            AdjudicationDecision.EXEMPT: "MANUAL_EXEMPT",
        }[adjudication.decision]
    if member.status == MemberStatus.COMPLETED:
        return "PRODUCT_ID_MATCHED"
    if member.status == MemberStatus.NOT_COMPLETED:
        return "CONFIRMED_PRODUCT_NOT_PRESENT"
    if member.status == MemberStatus.UNRESOLVED:
        return "DATA_UNRESOLVED"
    if member.status == MemberStatus.EXEMPT:
        return "MANUAL_EXEMPT"
    return "TASK_CANCELLED"


async def materialize_external_result(
    session: AsyncSession,
    member_id: str,
) -> ExternalCooperationResult | None:
    """Create an immutable external result in the member-changing transaction.

    Repeated calls for the same semantic result are no-ops. A later different
    result becomes RESULT_CORRECTED with a strictly increasing version.
    """

    task = await session.scalar(
        select(ExternalCooperationTask)
        .where(ExternalCooperationTask.activity_member_id == member_id)
        .with_for_update()
    )
    if task is None:
        return None
    mapping = await session.get(ExternalActivityMapping, task.activity_mapping_id)
    if mapping is None:  # pragma: no cover - database invariant
        raise RuntimeError("external activity mapping disappeared")
    member = await session.get(ActivityMember, member_id, with_for_update=True)
    if member is None or member.status not in MEMBER_TERMINAL:
        return None

    desired_result = _external_result(member.status)
    latest = await session.scalar(
        select(ExternalCooperationResult)
        .where(ExternalCooperationResult.cooperation_task_id == task.id)
        .order_by(ExternalCooperationResult.result_version.desc())
        .limit(1)
        .with_for_update()
    )
    adjudication = await _latest_adjudication(session, member.id)
    observation = (
        await _matched_history_observation(session, member.id)
        if desired_result == ExternalResult.COMPLETED
        else None
    )
    verified_at = now_utc()
    evidence_date = None
    evidence: dict[str, Any] = {"memberStatusReason": member.status_reason}
    if observation is not None:
        evidence.update(
            {
                "historyObservationId": observation.id,
                "queryStartDate": observation.query_start_date.isoformat(),
                "queryEndDate": observation.query_end_date.isoformat(),
                "temporalPrecision": observation.temporal_precision,
                "capturedAt": observation.captured_at.isoformat(),
            }
        )
        if observation.query_start_date == observation.query_end_date:
            evidence_date = observation.query_start_date
    if adjudication is not None:
        evidence["manualAdjudicationId"] = adjudication.id

    evidence_source = (
        "MANUAL_ADJUDICATION"
        if adjudication is not None
        else (
            "CHANMAMA_DAILY_PRODUCTS"
            if observation is not None or (member.status_reason or "").startswith("CHANMAMA_")
            else "ACTIVITY_STATE"
        )
    )
    reason_code = _reason_code(member, adjudication)
    if (
        latest is not None
        and latest.result == desired_result
        and latest.data_quality == member.data_quality
        and latest.reason_code == reason_code
        and latest.evidence_source == evidence_source
        and latest.evidence_date == evidence_date
        and latest.evidence == evidence
        and latest.source_adjudication_id
        == (adjudication.id if adjudication is not None else None)
    ):
        task.status = _task_status(desired_result)
        return None

    version = (latest.result_version if latest is not None else 0) + 1
    event_type = (
        ExternalResultEventType.RESULT_FINALIZED
        if latest is None
        else ExternalResultEventType.RESULT_CORRECTED
    )
    result = ExternalCooperationResult(
        cooperation_task_id=task.id,
        result_version=version,
        event_id=new_uuid(),
        event_type=event_type,
        result=desired_result,
        evidence_date=evidence_date,
        verified_at=verified_at,
        evidence_source=evidence_source,
        data_quality=member.data_quality,
        reason_code=reason_code,
        evidence=evidence,
        source_adjudication_id=adjudication.id if adjudication is not None else None,
        corrects_result_id=latest.id if latest is not None else None,
        created_at=verified_at,
    )
    session.add(result)
    await session.flush()
    payload = ExternalResultPayload(
        event_id=result.event_id,
        event_type=event_type,
        result_version=version,
        external_activity_id=mapping.external_activity_id,
        cooperation_id=task.cooperation_id,
        kol_id=task.kol_id,
        goods_id=task.goods_id,
        result=desired_result,
        verification_start_date=task.verification_start_date,
        verification_end_date=task.verification_end_date,
        evidence_date=evidence_date,
        verified_at=verified_at,
        evidence_source=evidence_source,
        data_quality=member.data_quality,
        reason_code=reason_code,
    ).model_dump(mode="json", by_alias=True)
    delivery = ExternalCallbackDelivery(
        result_id=result.id,
        cooperation_task_id=task.id,
        event_id=result.event_id,
        callback_url=task.callback_url,
        payload=payload,
        status=ExternalCallbackStatus.PENDING,
        attempt_count=0,
        cycle_attempt_count=0,
        max_attempts=len(get_settings().external_callback_retry_schedule) + 1,
        next_attempt_at=verified_at,
        manual_replay_count=0,
    )
    session.add(delivery)
    await session.flush()
    task.current_result_version = version
    task.last_result_at = verified_at
    task.status = _task_status(desired_result)
    task.version += 1
    return result


async def reconcile_external_results(
    session: AsyncSession,
    *,
    member_id: str | None = None,
    activity_id: str | None = None,
    limit: int = 200,
) -> int:
    statement = (
        select(ActivityMember.id)
        .join(
            ExternalCooperationTask,
            ExternalCooperationTask.activity_member_id == ActivityMember.id,
        )
        .where(ActivityMember.status.in_(MEMBER_TERMINAL))
        .order_by(ActivityMember.updated_at, ActivityMember.id)
        .limit(limit)
    )
    if member_id is not None:
        statement = statement.where(ActivityMember.id == member_id)
    if activity_id is not None:
        statement = statement.where(ActivityMember.activity_id == activity_id)
    member_ids = list(await session.scalars(statement))
    created = 0
    for current_member_id in member_ids:
        if await materialize_external_result(session, current_member_id) is not None:
            created += 1
    return created


async def claim_callback_deliveries(
    session: AsyncSession,
    *,
    worker_id: str,
    limit: int = 20,
) -> list[tuple[ExternalCallbackDelivery, ExternalCallbackAttempt]]:
    now = now_utc()
    older = aliased(ExternalCallbackDelivery)
    blocking_older_delivery = exists(
        select(older.id).where(
            older.cooperation_task_id == ExternalCallbackDelivery.cooperation_task_id,
            older.created_at < ExternalCallbackDelivery.created_at,
            older.status.in_(
                (
                    ExternalCallbackStatus.PENDING,
                    ExternalCallbackStatus.RETRY,
                    ExternalCallbackStatus.IN_FLIGHT,
                )
            ),
        )
    )
    deliveries = list(
        await session.scalars(
            select(ExternalCallbackDelivery)
            .where(
                or_(
                    (
                        ExternalCallbackDelivery.status.in_(
                            (ExternalCallbackStatus.PENDING, ExternalCallbackStatus.RETRY)
                        )
                        & (ExternalCallbackDelivery.next_attempt_at <= now)
                    ),
                    (
                        (ExternalCallbackDelivery.status == ExternalCallbackStatus.IN_FLIGHT)
                        & (ExternalCallbackDelivery.lease_expires_at < now)
                    ),
                ),
                ~blocking_older_delivery,
            )
            .order_by(
                ExternalCallbackDelivery.next_attempt_at,
                ExternalCallbackDelivery.created_at,
            )
            .with_for_update(skip_locked=True)
            .limit(limit)
        )
    )
    claimed: list[tuple[ExternalCallbackDelivery, ExternalCallbackAttempt]] = []
    for delivery in deliveries:
        manual = bool(
            delivery.last_replayed_at is not None
            and (
                delivery.last_attempt_at is None
                or delivery.last_attempt_at < delivery.last_replayed_at
            )
        )
        delivery.status = ExternalCallbackStatus.IN_FLIGHT
        delivery.lease_owner = worker_id
        delivery.lease_expires_at = now + timedelta(
            seconds=get_settings().external_callback_lease_seconds
        )
        delivery.attempt_count += 1
        delivery.cycle_attempt_count += 1
        delivery.last_attempt_at = now
        attempt = ExternalCallbackAttempt(
            delivery_id=delivery.id,
            attempt_number=delivery.attempt_count,
            trigger=(
                ExternalCallbackAttemptTrigger.MANUAL_REPLAY
                if manual
                else ExternalCallbackAttemptTrigger.AUTOMATIC
            ),
            request_timestamp=int(now.timestamp()),
            request_nonce=secrets.token_urlsafe(24),
            started_at=now,
        )
        session.add(attempt)
        claimed.append((delivery, attempt))
    await session.flush()
    return claimed


async def finish_callback_attempt(
    session: AsyncSession,
    *,
    delivery_id: str,
    attempt_id: str,
    worker_id: str,
    transport: CallbackTransportResult,
) -> None:
    now = now_utc()
    delivery = await session.get(
        ExternalCallbackDelivery, delivery_id, with_for_update=True
    )
    attempt = await session.get(ExternalCallbackAttempt, attempt_id, with_for_update=True)
    if delivery is None or attempt is None:
        raise NotFound("external callback attempt not found")
    if (
        delivery.status != ExternalCallbackStatus.IN_FLIGHT
        or delivery.lease_owner != worker_id
        or attempt.attempt_number != delivery.attempt_count
    ):
        raise Conflict("external callback lease is stale")

    attempt.finished_at = now
    attempt.http_status = transport.status_code
    attempt.response_body = transport.response_body
    attempt.error_type = transport.error_code
    attempt.error_message = transport.error_message
    attempt.duration_ms = transport.duration_ms
    delivery.last_http_status = transport.status_code
    delivery.last_response_body = transport.response_body
    delivery.last_error_type = transport.error_code
    delivery.last_error = transport.error_message
    delivery.lease_owner = None
    delivery.lease_expires_at = None
    if transport.succeeded:
        attempt.outcome = ExternalCallbackAttemptOutcome.DELIVERED
        delivery.status = ExternalCallbackStatus.DELIVERED
        delivery.delivered_at = now
        return

    if delivery.cycle_attempt_count >= delivery.max_attempts:
        attempt.outcome = ExternalCallbackAttemptOutcome.PERMANENT_FAILURE
        delivery.status = ExternalCallbackStatus.DEAD
        delivery.dead_at = now
        return
    attempt.outcome = ExternalCallbackAttemptOutcome.RETRYABLE_FAILURE
    schedule = get_settings().external_callback_retry_schedule
    delay = schedule[min(delivery.cycle_attempt_count - 1, len(schedule) - 1)]
    delivery.status = ExternalCallbackStatus.RETRY
    delivery.next_attempt_at = now + timedelta(seconds=delay)


async def replay_dead_callback(
    session: AsyncSession,
    *,
    delivery_id: str,
    user_id: str,
) -> ExternalCallbackDelivery:
    delivery = await session.get(
        ExternalCallbackDelivery, delivery_id, with_for_update=True
    )
    if delivery is None:
        raise NotFound("external callback delivery not found")
    if delivery.status != ExternalCallbackStatus.DEAD:
        raise Conflict("only a dead callback delivery can be replayed")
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
    delivery.last_replayed_by_api_credential_id = user_id
    return delivery


async def list_callback_deliveries(
    session: AsyncSession,
    *,
    status: ExternalCallbackStatus | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[ExternalCallbackDelivery], int]:
    filters = []
    if status is not None:
        filters.append(ExternalCallbackDelivery.status == status)
    statement = select(ExternalCallbackDelivery).where(*filters)
    rows = list(
        await session.scalars(
            statement.order_by(
                ExternalCallbackDelivery.created_at.desc(),
                ExternalCallbackDelivery.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    )
    count = int(
        (
            await session.scalar(
                select(func.count())
                .select_from(ExternalCallbackDelivery)
                .where(*filters)
            )
        )
        or 0
    )
    return rows, count

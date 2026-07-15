from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.enums import (
    ActivityStatus,
    ExternalCooperationStatus,
    HistoryScanStatus,
)
from app.models import (
    Activity,
    ActivityMember,
    AuditLog,
    ExternalActivityMapping,
    ExternalCallbackAttempt,
    ExternalCallbackDelivery,
    ExternalCooperationResult,
    ExternalCooperationTask,
    ExternalInboundEvent,
    ExternalRequestNonce,
    HistoryProductObservation,
    HistoryProductScan,
    HistoryScanConsumer,
    IdempotencyRecord,
    Influencer,
    ManualAdjudication,
)
from app.services.events import now_utc

_TERMINAL_HISTORY_SCAN_STATUSES = (
    HistoryScanStatus.SUCCEEDED,
    HistoryScanStatus.PARTIAL,
    HistoryScanStatus.FAILED,
    HistoryScanStatus.CANCELLED,
)
_TERMINAL_ACTIVITY_STATUSES = (ActivityStatus.FINISHED, ActivityStatus.CANCELLED)
_ACTIVE_EXTERNAL_TASK_STATUSES = (
    ExternalCooperationStatus.RECEIVED,
    ExternalCooperationStatus.VERIFYING,
)


async def _prune_expired_business_graphs(
    session: AsyncSession, *, cutoff: datetime
) -> dict[str, int]:
    """Delete terminal activity graphs only when every retained fact is older.

    The graph is removed in FK-safe order. A recent correction, callback state,
    inbound event or adjudication keeps the complete graph queryable for a full
    three years from that latest fact.
    """

    recent_result = (
        select(ExternalCooperationResult.id)
        .join(
            ExternalCooperationTask,
            ExternalCooperationTask.id == ExternalCooperationResult.cooperation_task_id,
        )
        .where(
            ExternalCooperationTask.activity_mapping_id == ExternalActivityMapping.id,
            ExternalCooperationResult.created_at >= cutoff,
        )
        .exists()
    )
    recent_delivery = (
        select(ExternalCallbackDelivery.id)
        .join(
            ExternalCooperationTask,
            ExternalCooperationTask.id == ExternalCallbackDelivery.cooperation_task_id,
        )
        .where(
            ExternalCooperationTask.activity_mapping_id == ExternalActivityMapping.id,
            ExternalCallbackDelivery.updated_at >= cutoff,
        )
        .exists()
    )
    recent_adjudication = exists(
        select(ManualAdjudication.id).where(
            ManualAdjudication.activity_id == ExternalActivityMapping.activity_id,
            ManualAdjudication.created_at >= cutoff,
        )
    )
    mapping_ids = list(
        await session.scalars(
            select(ExternalActivityMapping.id)
            .join(Activity, Activity.id == ExternalActivityMapping.activity_id)
            .where(
                Activity.status.in_(_TERMINAL_ACTIVITY_STATUSES),
                func.coalesce(Activity.finished_at, Activity.cancelled_at, Activity.updated_at)
                < cutoff,
                ~exists(
                    select(ExternalCooperationTask.id).where(
                        ExternalCooperationTask.activity_mapping_id
                        == ExternalActivityMapping.id,
                        or_(
                            ExternalCooperationTask.updated_at >= cutoff,
                            ExternalCooperationTask.status.in_(_ACTIVE_EXTERNAL_TASK_STATUSES),
                        ),
                    )
                ),
                ~exists(
                    select(ExternalInboundEvent.id).where(
                        ExternalInboundEvent.activity_mapping_id
                        == ExternalActivityMapping.id,
                        ExternalInboundEvent.received_at >= cutoff,
                    )
                ),
                ~recent_result,
                ~recent_delivery,
                ~recent_adjudication,
            )
            .order_by(Activity.finished_at, ExternalActivityMapping.id)
            .limit(500)
        )
    )
    if not mapping_ids:
        return {"business_graphs_deleted": 0, "business_tasks_deleted": 0}

    rows = (
        await session.execute(
            select(ExternalActivityMapping.id, ExternalActivityMapping.activity_id).where(
                ExternalActivityMapping.id.in_(mapping_ids)
            )
        )
    ).all()
    activity_ids = [activity_id for _mapping_id, activity_id in rows]
    task_ids = list(
        await session.scalars(
            select(ExternalCooperationTask.id).where(
                ExternalCooperationTask.activity_mapping_id.in_(mapping_ids)
            )
        )
    )
    result_ids = (
        list(
            await session.scalars(
                select(ExternalCooperationResult.id).where(
                    ExternalCooperationResult.cooperation_task_id.in_(task_ids)
                )
            )
        )
        if task_ids
        else []
    )
    if result_ids:
        await session.execute(
            update(ExternalCooperationResult)
            .where(ExternalCooperationResult.id.in_(result_ids))
            .values(corrects_result_id=None)
        )
    if task_ids:
        await session.execute(
            delete(ExternalCallbackDelivery).where(
                ExternalCallbackDelivery.cooperation_task_id.in_(task_ids)
            )
        )
        await session.execute(
            delete(ExternalCooperationResult).where(
                ExternalCooperationResult.cooperation_task_id.in_(task_ids)
            )
        )
    if task_ids:
        await session.execute(
            delete(ExternalInboundEvent).where(
                or_(
                    ExternalInboundEvent.activity_mapping_id.in_(mapping_ids),
                    ExternalInboundEvent.cooperation_task_id.in_(task_ids),
                )
            )
        )
    else:
        await session.execute(
            delete(ExternalInboundEvent).where(
                ExternalInboundEvent.activity_mapping_id.in_(mapping_ids)
            )
        )
    tasks_deleted = 0
    if task_ids:
        deleted = await session.execute(
            delete(ExternalCooperationTask).where(ExternalCooperationTask.id.in_(task_ids))
        )
        tasks_deleted = int(getattr(deleted, "rowcount", 0) or 0)
    await session.execute(
        delete(ExternalActivityMapping).where(ExternalActivityMapping.id.in_(mapping_ids))
    )
    # Activity cascades members, consumers and manual adjudications. Shared
    # influencer and scan facts remain until independently unreferenced/expired.
    await session.execute(delete(Activity).where(Activity.id.in_(activity_ids)))
    return {
        "business_graphs_deleted": len(mapping_ids),
        "business_tasks_deleted": tasks_deleted,
    }


async def enforce_retention(session: AsyncSession) -> dict[str, int]:
    """Apply retention to the API-only component's append-only and scan data.

    External results, callback deliveries, cooperation tasks and activities form
    one queryable business graph.  They are intentionally not pruned piecemeal:
    deleting only one node would make status queries or callback replay
    unverifiable.  This routine removes independently expirable records and
    complete history-scan aggregates only.
    """

    settings = get_settings()
    now = now_utc()
    observation_cutoff = now - timedelta(days=settings.observation_retention_days)
    business_cutoff = now - timedelta(days=settings.business_retention_days)

    graph_counts = await _prune_expired_business_graphs(session, cutoff=business_cutoff)

    orphan_scans_deleted = await session.execute(
        delete(HistoryProductScan).where(
            ~exists(
                select(HistoryScanConsumer.id).where(
                    HistoryScanConsumer.scan_id == HistoryProductScan.id
                )
            )
        )
    )

    # A scan can live through several attempts. Clear old response summaries
    # even when a newer retry keeps the aggregate inside the 180-day window.
    history_raw_cleared = await session.execute(
        update(HistoryProductObservation)
        .where(HistoryProductObservation.received_at < observation_cutoff)
        .values(raw_summary={})
    )
    # Pages, observations and consumers all cascade from the scan. Active or
    # retryable work is never eligible, regardless of age.
    history_scans_deleted = await session.execute(
        delete(HistoryProductScan).where(
            HistoryProductScan.status.in_(_TERMINAL_HISTORY_SCAN_STATUSES),
            HistoryProductScan.updated_at < observation_cutoff,
        )
    )
    orphan_influencers_deleted = await session.execute(
        delete(Influencer).where(
            ~exists(
                select(ActivityMember.id).where(
                    ActivityMember.influencer_id == Influencer.id
                )
            ),
            ~exists(
                select(HistoryProductScan.id).where(
                    HistoryProductScan.influencer_id == Influencer.id
                )
            ),
        )
    )

    idempotency_deleted = await session.execute(
        delete(IdempotencyRecord).where(IdempotencyRecord.expires_at < now)
    )
    nonces_deleted = await session.execute(
        delete(ExternalRequestNonce).where(ExternalRequestNonce.expires_at < now)
    )

    callback_attempts_deleted = await session.execute(
        delete(ExternalCallbackAttempt).where(
            ExternalCallbackAttempt.created_at < business_cutoff
        )
    )
    inbound_events_deleted = await session.execute(
        delete(ExternalInboundEvent).where(ExternalInboundEvent.received_at < business_cutoff)
    )
    adjudications_deleted = await session.execute(
        delete(ManualAdjudication).where(ManualAdjudication.created_at < business_cutoff)
    )
    audit_deleted = await session.execute(
        delete(AuditLog).where(AuditLog.created_at < business_cutoff)
    )

    return {
        **graph_counts,
        "orphan_history_scans_deleted": int(
            getattr(orphan_scans_deleted, "rowcount", 0) or 0
        ),
        "history_raw_summaries_cleared": int(
            getattr(history_raw_cleared, "rowcount", 0)
        ),
        "history_scans_deleted": int(getattr(history_scans_deleted, "rowcount", 0)),
        "orphan_influencers_deleted": int(
            getattr(orphan_influencers_deleted, "rowcount", 0) or 0
        ),
        "idempotency_records_deleted": int(getattr(idempotency_deleted, "rowcount", 0)),
        "external_nonces_deleted": int(getattr(nonces_deleted, "rowcount", 0)),
        "external_callback_attempts_deleted": int(
            getattr(callback_attempts_deleted, "rowcount", 0)
        ),
        "external_inbound_events_deleted": int(
            getattr(inbound_events_deleted, "rowcount", 0)
        ),
        "manual_adjudications_deleted": int(
            getattr(adjudications_deleted, "rowcount", 0)
        ),
        "audit_logs_deleted": int(getattr(audit_deleted, "rowcount", 0)),
    }

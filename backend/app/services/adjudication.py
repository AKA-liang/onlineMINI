from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import AdjudicationDecision, MemberStatus
from app.models import ActivityMember, ManualAdjudication
from app.services.errors import NotFound
from app.services.events import ActorContext, add_audit, now_utc
from app.services.external_results import materialize_external_result

DECISION_STATUS = {
    AdjudicationDecision.COMPLETED: MemberStatus.COMPLETED,
    AdjudicationDecision.NOT_COMPLETED: MemberStatus.NOT_COMPLETED,
    AdjudicationDecision.EXEMPT: MemberStatus.EXEMPT,
}


async def adjudicate(
    session: AsyncSession,
    member_id: str,
    decision: AdjudicationDecision,
    reason: str,
    actor: ActorContext,
) -> ManualAdjudication:
    if actor.api_credential_id is None:
        raise ValueError("manual adjudication requires an operations API credential")
    member = await session.scalar(
        select(ActivityMember).where(ActivityMember.id == member_id).with_for_update()
    )
    if member is None:
        raise NotFound("activity member not found")
    before = member.status
    record = ManualAdjudication(
        activity_id=member.activity_id,
        activity_member_id=member.id,
        decision=decision,
        reason=reason,
        evidence={"prior_status": before.value},
        adjudicated_by_api_credential_id=actor.api_credential_id,
        created_at=now_utc(),
    )
    session.add(record)
    await session.flush()
    member.status = DECISION_STATUS[decision]
    member.status_reason = f"MANUAL_ADJUDICATION:{record.id}"
    member.version += 1
    if decision == AdjudicationDecision.COMPLETED and member.completed_at is None:
        member.completed_at = now_utc()
    elif decision != AdjudicationDecision.COMPLETED:
        member.completed_at = None
    add_audit(
        session,
        actor=actor,
        action="activity.member_adjudicated",
        resource_type="activity_member",
        resource_id=member.id,
        before={"status": before.value},
        after={"status": member.status.value, "adjudication_id": record.id},
        reason=reason,
    )
    await materialize_external_result(session, member.id)
    return record

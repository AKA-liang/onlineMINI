from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.enums import ActivityStatus, DataQuality, MemberStatus
from app.models import Activity, ActivityMember, Influencer
from app.schemas.activity import ActivityCreate, MembersAdd
from app.services.errors import Conflict, NotFound
from app.services.events import ActorContext, add_audit, now_utc
from app.services.external_results import materialize_external_result
from app.services.normalization import normalize_douyin_id, normalize_product_id

ACTIONABLE = (MemberStatus.PENDING, MemberStatus.VERIFYING)


async def get_activity(session: AsyncSession, activity_id: str, lock: bool = False) -> Activity:
    statement = select(Activity).where(Activity.id == activity_id)
    if lock:
        statement = statement.with_for_update()
    activity = await session.scalar(statement)
    if activity is None:
        raise NotFound("activity not found")
    return activity


def _initial_activity_state(start_at: datetime, end_at: datetime) -> ActivityStatus:
    now = now_utc()
    if now < start_at:
        return ActivityStatus.SCHEDULED
    if now <= end_at:
        return ActivityStatus.ACTIVE
    return ActivityStatus.SETTLING


async def create_activity(
    session: AsyncSession, payload: ActivityCreate, actor: ActorContext
) -> Activity:
    status = _initial_activity_state(payload.start_at, payload.end_at)
    activity = Activity(
        name=payload.name.strip(),
        product_id=normalize_product_id(payload.product_id),
        start_at=payload.start_at,
        end_at=payload.end_at,
        status=status,
        published_at=now_utc(),
        settling_deadline_at=(
            payload.end_at + timedelta(hours=get_settings().daily_history_settlement_deadline_hours)
            if status == ActivityStatus.SETTLING
            else None
        ),
        version=1,
    )
    session.add(activity)
    await session.flush()
    add_audit(
        session,
        actor=actor,
        action="activity.created",
        resource_type="activity",
        resource_id=activity.id,
        after={
            "name": activity.name,
            "product_id": activity.product_id,
            "status": activity.status.value,
        },
    )
    return activity


async def list_activities(
    session: AsyncSession, *, limit: int = 100, offset: int = 0
) -> list[Activity]:
    result = await session.scalars(
        select(Activity)
        .order_by(Activity.created_at.desc(), Activity.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(result)


async def count_activities(session: AsyncSession) -> int:
    return int((await session.scalar(select(func.count()).select_from(Activity))) or 0)


async def activity_counts(session: AsyncSession, activity_id: str) -> tuple[int, int]:
    total = int(
        (
            await session.scalar(
                select(func.count())
                .select_from(ActivityMember)
                .where(ActivityMember.activity_id == activity_id)
            )
        )
        or 0
    )
    completed = int(
        (
            await session.scalar(
                select(func.count())
                .select_from(ActivityMember)
                .where(
                    ActivityMember.activity_id == activity_id,
                    ActivityMember.status == MemberStatus.COMPLETED,
                )
            )
        )
        or 0
    )
    return total, completed


async def activity_counts_bulk(
    session: AsyncSession, activity_ids: list[str]
) -> dict[str, tuple[int, int]]:
    if not activity_ids:
        return {}
    rows = (
        await session.execute(
            select(
                ActivityMember.activity_id,
                func.count(ActivityMember.id),
                func.count(ActivityMember.id).filter(
                    ActivityMember.status == MemberStatus.COMPLETED
                ),
            )
            .where(ActivityMember.activity_id.in_(activity_ids))
            .group_by(ActivityMember.activity_id)
        )
    ).all()
    return {activity_id: (int(total), int(completed)) for activity_id, total, completed in rows}


async def activity_detail(session: AsyncSession, activity_id: str) -> Activity:
    activity = await session.scalar(
        select(Activity)
        .where(Activity.id == activity_id)
        .options(selectinload(Activity.members).selectinload(ActivityMember.influencer))
    )
    if activity is None:
        raise NotFound("activity not found")
    return activity


async def add_members(
    session: AsyncSession,
    activity_id: str,
    payload: MembersAdd,
    actor: ActorContext,
) -> tuple[list[ActivityMember], list[ActivityMember]]:
    activity = await get_activity(session, activity_id, lock=True)
    if activity.status not in {
        ActivityStatus.SCHEDULED,
        ActivityStatus.ACTIVE,
        ActivityStatus.SETTLING,
        # A cooperation may arrive after the activity-level settlement job has
        # closed the aggregate. The external service immediately marks that
        # newly attached member UNRESOLVED, preserving reliable acceptance.
        ActivityStatus.FINISHED,
    }:
        raise Conflict("members cannot be added to a terminal activity")
    created: list[ActivityMember] = []
    existing_members: list[ActivityMember] = []
    for item in payload.members:
        display, normalized = normalize_douyin_id(item.douyin_id)
        influencer = await session.scalar(
            select(Influencer).where(Influencer.douyin_account_normalized == normalized)
        )
        if influencer is None:
            influencer = Influencer(
                douyin_account=display,
                douyin_account_normalized=normalized,
                version=1,
            )
            session.add(influencer)
            await session.flush()
        member = await session.scalar(
            select(ActivityMember).where(
                ActivityMember.activity_id == activity.id,
                ActivityMember.influencer_id == influencer.id,
            )
        )
        if member is not None:
            existing_members.append(member)
            continue
        member = ActivityMember(
            activity_id=activity.id,
            influencer_id=influencer.id,
            # The partner's date window is authoritative. A late CLAIMED event
            # is allowed to scan the whole declared window; claimedAt is audit only.
            effective_at=activity.start_at,
            status=(
                MemberStatus.PENDING
                if activity.status == ActivityStatus.SCHEDULED
                else MemberStatus.VERIFYING
            ),
            data_quality=DataQuality.GOOD,
            version=1,
        )
        session.add(member)
        await session.flush()
        created.append(member)
    add_audit(
        session,
        actor=actor,
        action="activity.members_added",
        resource_type="activity",
        resource_id=activity.id,
        after={"created_member_ids": [member.id for member in created]},
    )
    return created, existing_members


async def publish_activity(
    session: AsyncSession, activity_id: str, actor: ActorContext
) -> Activity:
    """Compatibility boundary for the external event service.

    API-only activities are created already published; this call only advances
    a scheduled activity when its date window has begun.
    """

    activity = await get_activity(session, activity_id, lock=True)
    before = activity.status
    now = now_utc()
    if activity.status == ActivityStatus.SCHEDULED and activity.start_at <= now:
        activity.status = (
            ActivityStatus.ACTIVE if activity.end_at >= now else ActivityStatus.SETTLING
        )
        activity.version += 1
    activity.published_at = activity.published_at or now
    if activity.status == ActivityStatus.SETTLING:
        activity.settling_deadline_at = activity.end_at + timedelta(
            hours=get_settings().daily_history_settlement_deadline_hours
        )
    if activity.status in {ActivityStatus.ACTIVE, ActivityStatus.SETTLING}:
        members = await session.scalars(
            select(ActivityMember).where(
                ActivityMember.activity_id == activity.id,
                ActivityMember.status == MemberStatus.PENDING,
            )
        )
        for member in members:
            member.status = MemberStatus.VERIFYING
    if activity.status != before:
        add_audit(
            session,
            actor=actor,
            action="activity.advanced",
            resource_type="activity",
            resource_id=activity.id,
            before={"status": before.value},
            after={"status": activity.status.value},
        )
    return activity


async def extend_activity(
    session: AsyncSession,
    activity_id: str,
    end_at: datetime,
    reason: str,
    actor: ActorContext,
) -> Activity:
    activity = await get_activity(session, activity_id, lock=True)
    if activity.status not in {
        ActivityStatus.SCHEDULED,
        ActivityStatus.ACTIVE,
        ActivityStatus.SETTLING,
    }:
        raise Conflict("activity is not extendable")
    if end_at <= activity.end_at:
        raise Conflict("end time may only be extended")
    previous = activity.end_at
    activity.end_at = end_at
    now = now_utc()
    if activity.start_at > now:
        activity.status = ActivityStatus.SCHEDULED
        activity.settling_deadline_at = None
    elif end_at >= now:
        activity.status = ActivityStatus.ACTIVE
        activity.settling_deadline_at = None
    else:
        activity.status = ActivityStatus.SETTLING
        activity.settling_deadline_at = end_at + timedelta(
            hours=get_settings().daily_history_settlement_deadline_hours
        )
    activity.version += 1
    add_audit(
        session,
        actor=actor,
        action="activity.extended",
        resource_type="activity",
        resource_id=activity.id,
        before={"end_at": previous.isoformat()},
        after={"end_at": end_at.isoformat()},
        reason=reason,
    )
    return activity


async def _recompute_monitoring(session: AsyncSession, influencer_id: str) -> None:
    """No-op compatibility hook retained while history callers are upgraded."""

    del session, influencer_id


async def reconcile_unneeded_monitoring(session: AsyncSession) -> list[str]:
    del session
    return []


async def cancel_member(
    session: AsyncSession, member_id: str, reason: str, actor: ActorContext
) -> ActivityMember:
    member = await session.scalar(
        select(ActivityMember).where(ActivityMember.id == member_id).with_for_update()
    )
    if member is None:
        raise NotFound("activity member not found")
    if member.status not in ACTIONABLE:
        raise Conflict("only an actionable member can be cancelled")
    member.status = MemberStatus.CANCELLED
    member.cancelled_at = now_utc()
    member.cancellation_reason = reason
    member.version += 1
    add_audit(
        session,
        actor=actor,
        action="activity.member_cancelled",
        resource_type="activity_member",
        resource_id=member.id,
        after={"status": member.status.value},
        reason=reason,
    )
    await materialize_external_result(session, member.id)
    return member


async def cancel_activity(
    session: AsyncSession, activity_id: str, reason: str, actor: ActorContext
) -> Activity:
    activity = await get_activity(session, activity_id, lock=True)
    if activity.status in {ActivityStatus.FINISHED, ActivityStatus.CANCELLED}:
        raise Conflict("activity is already terminal")
    activity.status = ActivityStatus.CANCELLED
    activity.cancelled_at = now_utc()
    activity.cancellation_reason = reason
    activity.version += 1
    members = list(
        await session.scalars(
            select(ActivityMember)
            .where(
                ActivityMember.activity_id == activity.id,
                ActivityMember.status.in_(ACTIONABLE),
            )
            .with_for_update()
        )
    )
    for member in members:
        member.status = MemberStatus.CANCELLED
        member.cancelled_at = activity.cancelled_at
        member.cancellation_reason = reason
        member.version += 1
        await materialize_external_result(session, member.id)
    add_audit(
        session,
        actor=actor,
        action="activity.cancelled",
        resource_type="activity",
        resource_id=activity.id,
        after={"status": activity.status.value},
        reason=reason,
    )
    return activity

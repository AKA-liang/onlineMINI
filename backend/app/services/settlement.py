from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import ActivityStatus, MemberStatus
from app.models import Activity, ActivityMember
from app.services.events import now_utc
from app.services.history import (
    daily_settlement_deadline,
    reconcile_expired_finished_daily_activity,
)

TERMINAL_MEMBERS = {
    MemberStatus.COMPLETED,
    MemberStatus.NOT_COMPLETED,
    MemberStatus.UNRESOLVED,
    MemberStatus.CANCELLED,
    MemberStatus.EXEMPT,
}


async def advance_activity_states(session: AsyncSession) -> dict[str, int]:
    """Advance the API-only, daily-Chanmama activity state machine.

    The history service owns positive and confirmed-negative decisions.  This
    The daily history coordinator owns 09:00 rolling scans. This state machine
    only advances aggregate states and converts still-undecidable members to
    UNRESOLVED at the 48-hour safety deadline.
    """

    now = now_utc()
    counts = {"activated": 0, "settling": 0, "finished": 0}

    scheduled = list(
        await session.scalars(
            select(Activity)
            .where(
                Activity.status == ActivityStatus.SCHEDULED,
                Activity.start_at <= now,
            )
            .with_for_update(skip_locked=True)
        )
    )
    for activity in scheduled:
        activity.status = (
            ActivityStatus.ACTIVE if activity.end_at > now else ActivityStatus.SETTLING
        )
        if activity.status == ActivityStatus.SETTLING:
            activity.settling_deadline_at = daily_settlement_deadline(activity)
        activity.version += 1
        scheduled_members = await session.scalars(
            select(ActivityMember).where(
                ActivityMember.activity_id == activity.id,
                ActivityMember.status == MemberStatus.PENDING,
            )
        )
        for member in scheduled_members:
            member.status = MemberStatus.VERIFYING
        counts["activated"] += 1

    ending = list(
        await session.scalars(
            select(Activity)
            .where(
                Activity.status == ActivityStatus.ACTIVE,
                Activity.end_at <= now,
            )
            .with_for_update(skip_locked=True)
        )
    )
    for activity in ending:
        activity.status = ActivityStatus.SETTLING
        activity.settling_deadline_at = daily_settlement_deadline(activity)
        activity.version += 1
        counts["settling"] += 1

    settling = list(
        await session.scalars(
            select(Activity)
            .where(Activity.status == ActivityStatus.SETTLING)
            .with_for_update(skip_locked=True)
        )
    )
    for activity in settling:
        deadline = daily_settlement_deadline(activity)
        if activity.settling_deadline_at != deadline:
            activity.settling_deadline_at = deadline

        if now >= deadline:
            await reconcile_expired_finished_daily_activity(session, activity.id)
            await session.flush()

        members = list(
            await session.scalars(
                select(ActivityMember)
                .where(ActivityMember.activity_id == activity.id)
                .with_for_update()
            )
        )
        undecided = [member for member in members if member.status not in TERMINAL_MEMBERS]
        if undecided:
            continue

        activity.status = ActivityStatus.FINISHED
        activity.finished_at = now
        activity.version += 1
        counts["finished"] += 1

    return counts

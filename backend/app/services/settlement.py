from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.enums import ActivityStatus, DataQuality, MemberStatus
from app.models import Activity, ActivityMember
from app.services.events import now_utc
from app.services.external_results import materialize_external_result
from app.services.history import (
    daily_history_ready_at,
    daily_settlement_deadline,
    request_activity_history_scans,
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
    coordinator starts scans after the one-hour indexing delay and converts
    still-undecidable members to UNRESOLVED only at the 48-hour deadline.
    """

    now = now_utc()
    settings = get_settings()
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

        if now >= daily_history_ready_at(activity):
            await request_activity_history_scans(
                session,
                activity.id,
                include_recent_7d=False,
                retry_incomplete=True,
                page_size=settings.chanmama_history_page_size,
            )
            # Consumer evaluation may have moved members to terminal states.
            await session.flush()

        members = list(
            await session.scalars(
                select(ActivityMember)
                .where(ActivityMember.activity_id == activity.id)
                .with_for_update()
            )
        )
        undecided = [member for member in members if member.status not in TERMINAL_MEMBERS]
        if undecided and now < deadline:
            continue

        for member in undecided:
            member.status = MemberStatus.UNRESOLVED
            member.status_reason = "CHANMAMA_DAILY_UNRESOLVED:NO_COMPLETE_HISTORY_SCAN"
            member.data_quality = DataQuality.DEGRADED
            member.version += 1
            await materialize_external_result(session, member.id)

        activity.status = ActivityStatus.FINISHED
        activity.finished_at = now
        activity.version += 1
        counts["finished"] += 1

    return counts

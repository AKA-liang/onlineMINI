# mypy: disable-error-code="untyped-decorator,no-any-return"
from __future__ import annotations

from app.database import AsyncSessionFactory
from app.services.retention import enforce_retention
from app.services.settlement import advance_activity_states
from app.tasks.celery_app import celery_app
from app.tasks.runtime import run_async


@celery_app.task(name="onlinemini.advance_activity_states")
def advance_states_task() -> dict[str, int]:
    async def work() -> dict[str, int]:
        async with AsyncSessionFactory() as session, session.begin():
            return await advance_activity_states(session)

    return run_async(work())


@celery_app.task(name="onlinemini.enforce_retention")
def enforce_retention_task() -> dict[str, int]:
    async def work() -> dict[str, int]:
        async with AsyncSessionFactory() as session, session.begin():
            return await enforce_retention(session)

    return run_async(work())

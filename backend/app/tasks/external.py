# mypy: disable-error-code="untyped-decorator,no-any-return"
from __future__ import annotations

import socket

from app.config import get_settings
from app.database import AsyncSessionFactory
from app.services.errors import Conflict
from app.services.external_callback_transport import (
    CallbackTransportResult,
    deliver_callback,
)
from app.services.external_cooperation import purge_expired_nonces
from app.services.external_results import (
    claim_callback_deliveries,
    finish_callback_attempt,
    reconcile_external_results,
)
from app.tasks.celery_app import celery_app
from app.tasks.runtime import run_async


@celery_app.task(name="onlinemini.reconcile_external_results")
def reconcile_external_results_task(
    member_id: str | None = None,
    activity_id: str | None = None,
) -> int:
    if not get_settings().external_cooperation_enabled:
        return 0

    async def work() -> int:
        async with AsyncSessionFactory() as session, session.begin():
            return await reconcile_external_results(
                session,
                member_id=member_id,
                activity_id=activity_id,
            )

    return int(run_async(work()))


@celery_app.task(name="onlinemini.dispatch_external_callbacks")
def dispatch_external_callbacks_task() -> int:
    if not get_settings().external_cooperation_enabled:
        return 0

    async def work() -> int:
        worker_id = f"{socket.gethostname()}:{dispatch_external_callbacks_task.request.id}"
        async with AsyncSessionFactory() as session, session.begin():
            claimed = await claim_callback_deliveries(
                session,
                worker_id=worker_id,
            )
        delivered = 0
        for delivery, attempt in claimed:
            try:
                transport = await deliver_callback(
                    delivery.callback_url,
                    delivery.payload,
                    request_timestamp=attempt.request_timestamp,
                    request_nonce=attempt.request_nonce,
                )
            except Exception as exc:  # pragma: no cover - final safety boundary
                transport = CallbackTransportResult(
                    succeeded=False,
                    status_code=None,
                    response_body=None,
                    error_code="CALLBACK_INTERNAL_ERROR",
                    error_message=str(exc)[:2000],
                    duration_ms=0,
                )
            try:
                async with AsyncSessionFactory() as session, session.begin():
                    await finish_callback_attempt(
                        session,
                        delivery_id=delivery.id,
                        attempt_id=attempt.id,
                        worker_id=worker_id,
                        transport=transport,
                    )
            except Conflict:
                # The lease expired and a newer worker owns the delivery. The
                # immutable attempt remains auditable; this worker must not win.
                continue
            if transport.succeeded:
                delivered += 1
        return delivered

    return int(run_async(work()))


@celery_app.task(name="onlinemini.purge_external_nonces")
def purge_external_nonces_task() -> int:
    async def work() -> int:
        async with AsyncSessionFactory() as session, session.begin():
            return await purge_expired_nonces(session)

    return int(run_async(work()))

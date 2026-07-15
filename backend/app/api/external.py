# ruff: noqa: B008
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.dependencies import db_session
from app.schemas.external import (
    ExternalCallbackDeliveryView,
    ExternalCooperationEvent,
    ExternalCooperationResultView,
    ExternalCooperationStatusResponse,
    ExternalCooperationTaskView,
    ExternalEventReceipt,
)
from app.services.external_cooperation import (
    claim_request_nonce,
    event_receipt,
    get_external_task_status,
    process_external_event,
)
from app.services.external_security import (
    ExternalHmacContext,
    ExternalSignatureError,
    verify_external_signature,
)

router = APIRouter(prefix="/external/live-cooperations", tags=["External cooperation"])


async def external_hmac_context(
    request: Request,
    _app_id: Annotated[str, Header(alias="X-JZSY-App-Id")],
    _timestamp: Annotated[str, Header(alias="X-JZSY-Timestamp")],
    _nonce: Annotated[str, Header(alias="X-JZSY-Nonce")],
    _signature: Annotated[str, Header(alias="X-JZSY-Sign")],
) -> ExternalHmacContext:
    if not get_settings().external_cooperation_enabled:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "external cooperation integration is disabled",
        )
    try:
        return verify_external_signature(request.headers, await request.body())
    except ExternalSignatureError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc


@router.post(
    "/events",
    response_model=ExternalEventReceipt,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        400: {"description": "Invalid business input"},
        401: {"description": "Invalid or expired HMAC signature"},
        409: {"description": "Idempotency or immutable-data conflict"},
        422: {"description": "Request schema validation failed"},
        503: {"description": "Integration disabled"},
    },
)
async def receive_external_event(
    payload: ExternalCooperationEvent,
    response: Response,
    session: AsyncSession = Depends(db_session),
    context: ExternalHmacContext = Depends(external_hmac_context),
) -> ExternalEventReceipt:
    # The nonce is committed independently. A correctly signed request that
    # reaches business validation must use a fresh nonce if corrected/retried.
    async with session.begin():
        nonce = await claim_request_nonce(session, context)
    async with session.begin():
        inbound, replay = await process_external_event(
            session, event=payload, context=context, nonce=nonce
        )
        receipt = event_receipt(inbound)
    if replay:
        response.status_code = status.HTTP_200_OK
        response.headers["Idempotent-Replay"] = "true"
    return receipt


@router.get(
    "/{cooperationId}/kols/{kolId}",
    response_model=ExternalCooperationStatusResponse,
    responses={
        401: {"description": "Invalid or expired HMAC signature"},
        404: {"description": "Cooperation task not found"},
        409: {"description": "Nonce was already used"},
        503: {"description": "Integration disabled"},
    },
)
async def get_external_cooperation_status(
    cooperation_id: Annotated[str, Path(alias="cooperationId")],
    kol_id: Annotated[str, Path(alias="kolId")],
    session: AsyncSession = Depends(db_session),
    context: ExternalHmacContext = Depends(external_hmac_context),
) -> ExternalCooperationStatusResponse:
    async with session.begin():
        await claim_request_nonce(session, context)
    async with session.begin():
        task, mapping, result, delivery = await get_external_task_status(
            session,
            app_id=context.app_id,
            cooperation_id=cooperation_id,
            kol_id=kol_id,
        )
        task_view = ExternalCooperationTaskView(
            id=task.id,
            app_id=task.app_id,
            external_activity_id=mapping.external_activity_id,
            cooperation_id=task.cooperation_id,
            kol_id=task.kol_id,
            douyin_account=task.douyin_account,
            goods_id=task.goods_id,
            verification_start_date=task.verification_start_date,
            verification_end_date=task.verification_end_date,
            timezone=task.timezone,
            claimed_at=task.claimed_at,
            status=task.status,
            current_result_version=task.current_result_version,
            activity_id=mapping.activity_id,
            activity_member_id=task.activity_member_id,
            cancelled_at=task.cancelled_at,
            cancellation_reason=task.cancellation_reason,
            last_result_at=task.last_result_at,
            created_at=task.created_at,
            updated_at=task.updated_at,
        )
        result_view = None
        if result is not None:
            result_view = ExternalCooperationResultView(
                id=result.id,
                cooperation_task_id=result.cooperation_task_id,
                event_id=result.event_id,
                event_type=result.event_type,
                result_version=result.result_version,
                external_activity_id=mapping.external_activity_id,
                cooperation_id=task.cooperation_id,
                kol_id=task.kol_id,
                goods_id=task.goods_id,
                result=result.result,
                verification_start_date=task.verification_start_date,
                verification_end_date=task.verification_end_date,
                evidence_date=result.evidence_date,
                verified_at=result.verified_at,
                evidence_source=result.evidence_source,
                data_quality=result.data_quality,
                reason_code=result.reason_code,
                created_at=result.created_at,
            )
        return ExternalCooperationStatusResponse(
            task=task_view,
            result=result_view,
            delivery=(
                ExternalCallbackDeliveryView.model_validate(delivery)
                if delivery is not None
                else None
            ),
        )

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
    get_external_verification_progress,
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
    _app_id: Annotated[
        str,
        Header(
            alias="X-JZSY-App-Id",
            description="合作方应用 ID，必须与签名原文中的 appId 完全一致。",
        ),
    ],
    _timestamp: Annotated[
        str,
        Header(
            alias="X-JZSY-Timestamp",
            description="Unix 秒级时间戳；允许与服务端时间相差最多 300 秒。",
        ),
    ],
    _nonce: Annotated[
        str,
        Header(
            alias="X-JZSY-Nonce",
            description="8～128 个可打印 ASCII 字符；同一 App ID 下不得重复使用。",
        ),
    ],
    _signature: Annotated[
        str,
        Header(
            alias="X-JZSY-Sign",
            description="基于实际请求体原始字节计算的 64 位小写十六进制 HMAC-SHA256。",
        ),
    ],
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
    summary="接收合作任务事件",
    description=(
        "接收 CLAIMED、CANCELLED 或 WINDOW_EXTENDED 事件。成功响应只表示事件已经可靠"
        "持久化并应用，不表示商品履约验证已经完成；终态通过回调和状态查询提供。"
    ),
    responses={
        400: {"description": "业务字段或操作不合法"},
        401: {"description": "HMAC 签名、App ID、时间戳或 nonce 无效"},
        409: {"description": "事件幂等冲突、nonce 重放或不可变业务数据冲突"},
        422: {"description": "请求 JSON 结构或字段类型校验失败"},
        503: {"description": "外部合作集成尚未启用"},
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
    summary="查询单个达人合作任务",
    description=(
        "按合作方合作单编号和达人编号查询任务、最新终态结果及其回调投递状态。"
        "GET 请求参与 HMAC 签名的原始请求体为空字节。"
    ),
    responses={
        401: {"description": "HMAC 签名、App ID、时间戳或 nonce 无效"},
        404: {"description": "合作任务不存在"},
        409: {"description": "nonce 已被使用"},
        503: {"description": "外部合作集成尚未启用"},
    },
)
async def get_external_cooperation_status(
    cooperation_id: Annotated[
        str,
        Path(alias="cooperationId", description="合作方合作单编号。"),
    ],
    kol_id: Annotated[
        str,
        Path(alias="kolId", description="合作方内部达人编号。"),
    ],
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
        progress = await get_external_verification_progress(
            session,
            task=task,
            mapping=mapping,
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
            progress=progress,
            result=result_view,
            delivery=(
                ExternalCallbackDeliveryView.model_validate(delivery)
                if delivery is not None
                else None
            ),
        )

# ruff: noqa: B008
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.helpers import begin_write, finish_write
from app.dependencies import db_session, idempotency_key, require_scope
from app.enums import ExternalCallbackStatus, ExternalCooperationStatus, HistoryScanStatus
from app.schemas.ops import (
    ChanmamaAccountHealthList,
    OpsAdjudicationCreate,
    OpsAdjudicationView,
    OpsCallbackDetail,
    OpsCallbackList,
    OpsCredentialCreate,
    OpsCredentialIssued,
    OpsCredentialList,
    OpsCredentialView,
    OpsOverview,
    OpsReasonRequest,
    OpsScanDetail,
    OpsScanList,
    OpsTaskList,
    OpsTaskView,
)
from app.security import Principal
from app.services import ops as service
from app.services.adjudication import adjudicate
from app.services.events import ActorContext

router = APIRouter(prefix="/ops", tags=["Operations"])


@router.get("/overview", response_model=OpsOverview)
async def get_overview(
    session: AsyncSession = Depends(db_session),
    _principal: Principal = Depends(require_scope("ops:read")),
) -> OpsOverview:
    return await service.overview(session)


@router.get("/tasks", response_model=OpsTaskList)
async def get_tasks(
    task_status: ExternalCooperationStatus | None = Query(default=None, alias="status"),
    external_activity_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(db_session),
    _principal: Principal = Depends(require_scope("ops:read")),
) -> OpsTaskList:
    return await service.list_tasks(
        session,
        status=task_status,
        external_activity_id=external_activity_id,
        limit=limit,
        offset=offset,
    )


@router.get("/tasks/{task_id}", response_model=OpsTaskView)
async def get_task(
    task_id: str,
    session: AsyncSession = Depends(db_session),
    _principal: Principal = Depends(require_scope("ops:read")),
) -> OpsTaskView:
    return await service.get_task(session, task_id)


@router.get("/scans", response_model=OpsScanList)
async def get_scans(
    scan_status: HistoryScanStatus | None = Query(default=None, alias="status"),
    influencer_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(db_session),
    _principal: Principal = Depends(require_scope("ops:read")),
) -> OpsScanList:
    return await service.list_scans(
        session,
        status=scan_status,
        influencer_id=influencer_id,
        limit=limit,
        offset=offset,
    )


@router.get("/scans/{scan_id}", response_model=OpsScanDetail)
async def get_scan(
    scan_id: str,
    session: AsyncSession = Depends(db_session),
    _principal: Principal = Depends(require_scope("ops:read")),
) -> OpsScanDetail:
    return await service.get_scan(session, scan_id)


@router.post("/scans/{scan_id}/retry", response_model=OpsScanDetail)
async def retry_scan(
    scan_id: str,
    payload: OpsReasonRequest,
    session: AsyncSession = Depends(db_session),
    principal: Principal = Depends(require_scope("ops:history:retry")),
    key: str = Depends(idempotency_key),
) -> OpsScanDetail | JSONResponse:
    async with session.begin():
        record, replay = await begin_write(
            session,
            principal,
            "ops.history_scan.retry",
            key,
            {"scan_id": scan_id, **payload.model_dump()},
        )
        if replay:
            return replay
        body = await service.retry_scan(
            session, scan_id=scan_id, reason=payload.reason, principal=principal
        )
        finish_write(record, body, resource_id=scan_id)
    return body


@router.get("/callbacks", response_model=OpsCallbackList)
async def get_callbacks(
    callback_status: ExternalCallbackStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(db_session),
    _principal: Principal = Depends(require_scope("ops:read")),
) -> OpsCallbackList:
    return await service.list_callbacks(
        session, status=callback_status, limit=limit, offset=offset
    )


@router.get("/callbacks/{delivery_id}", response_model=OpsCallbackDetail)
async def get_callback(
    delivery_id: str,
    session: AsyncSession = Depends(db_session),
    _principal: Principal = Depends(require_scope("ops:read")),
) -> OpsCallbackDetail:
    return await service.get_callback(session, delivery_id)


@router.post("/callbacks/{delivery_id}/replay", response_model=OpsCallbackDetail)
async def replay_callback(
    delivery_id: str,
    payload: OpsReasonRequest,
    session: AsyncSession = Depends(db_session),
    principal: Principal = Depends(require_scope("ops:callbacks:replay")),
    key: str = Depends(idempotency_key),
) -> OpsCallbackDetail | JSONResponse:
    async with session.begin():
        record, replay = await begin_write(
            session,
            principal,
            "ops.external_callback.replay",
            key,
            {"delivery_id": delivery_id, **payload.model_dump()},
        )
        if replay:
            return replay
        body = await service.replay_callback(
            session, delivery_id=delivery_id, reason=payload.reason, principal=principal
        )
        finish_write(record, body, resource_id=delivery_id)
    return body


@router.get("/providers/chanmama/accounts", response_model=ChanmamaAccountHealthList)
async def get_chanmama_accounts(
    _principal: Principal = Depends(require_scope("ops:read")),
) -> ChanmamaAccountHealthList:
    return await service.chanmama_account_health()


@router.post(
    "/members/{member_id}/adjudications",
    response_model=OpsAdjudicationView,
    status_code=status.HTTP_201_CREATED,
)
async def create_adjudication(
    member_id: str,
    payload: OpsAdjudicationCreate,
    session: AsyncSession = Depends(db_session),
    principal: Principal = Depends(require_scope("ops:adjudicate")),
    key: str = Depends(idempotency_key),
) -> OpsAdjudicationView | JSONResponse:
    async with session.begin():
        record, replay = await begin_write(
            session,
            principal,
            "ops.member.adjudicate",
            key,
            {"member_id": member_id, **payload.model_dump(mode="json")},
        )
        if replay:
            return replay
        adjudication = await adjudicate(
            session,
            member_id,
            payload.decision,
            payload.reason,
            ActorContext(api_credential_id=principal.subject),
        )
        body = OpsAdjudicationView.model_validate(adjudication)
        finish_write(record, body, status_code=201, resource_id=adjudication.id)
    return body


@router.post(
    "/credentials", response_model=OpsCredentialIssued, status_code=status.HTTP_201_CREATED
)
async def issue_credential(
    payload: OpsCredentialCreate,
    session: AsyncSession = Depends(db_session),
    principal: Principal = Depends(require_scope("ops:credentials:manage")),
    key: str = Depends(idempotency_key),
) -> OpsCredentialIssued | JSONResponse:
    async with session.begin():
        record, replay = await begin_write(
            session, principal, "ops.credential.issue", key, payload
        )
        if replay:
            return replay
        body = await service.issue_credential(session, payload, principal)
        replay_body = body.model_copy(
            update={
                "api_token": None,
                "token_returned": False,
                "message": "Token was returned only in the original response.",
            }
        )
        finish_write(record, replay_body, status_code=201, resource_id=body.id)
    return body


@router.get("/credentials", response_model=OpsCredentialList)
async def get_credentials(
    include_revoked: bool = Query(default=True),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(db_session),
    _principal: Principal = Depends(require_scope("ops:credentials:manage")),
) -> OpsCredentialList:
    return await service.list_credentials(
        session, include_revoked=include_revoked, limit=limit, offset=offset
    )


@router.post("/credentials/{credential_id}/revoke", response_model=OpsCredentialView)
async def revoke_credential(
    credential_id: str,
    payload: OpsReasonRequest,
    session: AsyncSession = Depends(db_session),
    principal: Principal = Depends(require_scope("ops:credentials:manage")),
    key: str = Depends(idempotency_key),
) -> OpsCredentialView | JSONResponse:
    async with session.begin():
        record, replay = await begin_write(
            session,
            principal,
            "ops.credential.revoke",
            key,
            {"credential_id": credential_id, **payload.model_dump()},
        )
        if replay:
            return replay
        body = await service.revoke_credential(
            session,
            credential_id=credential_id,
            reason=payload.reason,
            principal=principal,
        )
        finish_write(record, body, resource_id=credential_id)
    return body

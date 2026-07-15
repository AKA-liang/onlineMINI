from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, TypeAdapter
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings
from app.enums import (
    ActivityStatus,
    AdjudicationDecision,
    DataQuality,
    ExternalCallbackStatus,
    ExternalCooperationStatus,
    ExternalResult,
    ExternalResultEventType,
    HistoryConsumerStatus,
    HistoryScanStatus,
    MemberStatus,
)
from app.models import (
    Activity,
    ActivityMember,
    ApiCredential,
    ExternalActivityMapping,
    ExternalCallbackDelivery,
    ExternalCooperationResult,
    ExternalCooperationTask,
    ExternalInboundEvent,
    HistoryProductObservation,
    HistoryProductScan,
    HistoryProductScanPage,
    HistoryScanConsumer,
    Influencer,
)
from app.schemas.external import ExternalCooperationEvent
from app.services.adjudication import adjudicate
from app.services.errors import Conflict
from app.services.events import ActorContext
from app.services.external_cooperation import (
    claim_request_nonce,
    process_external_event,
)
from app.services.external_results import claim_callback_deliveries
from app.services.external_security import ExternalHmacContext
from app.services.history import (
    evaluate_scan_consumers,
    reconcile_expired_finished_daily_activity,
    request_activity_history_scans,
)
from app.services.retention import enforce_retention

pytestmark = pytest.mark.integration

APP_ID = "postgres-integration-partner"
CALLBACK_URL = "https://callback.example.test/result"
PRODUCT_A = "3827976174177484956"
PRODUCT_B = "3790843536421814430"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
EVENT_ADAPTER = TypeAdapter(ExternalCooperationEvent)


@dataclass
class FrozenClock:
    current: datetime

    def now(self) -> datetime:
        return self.current


def _integration_url() -> str:
    value = os.getenv("TEST_DATABASE_URL", "").strip()
    if not value:
        pytest.skip("set TEST_DATABASE_URL to an isolated PostgreSQL database")
    url = make_url(value)
    if url.drivername != "postgresql+asyncpg":
        pytest.fail("TEST_DATABASE_URL must use the postgresql+asyncpg driver")
    database = (url.database or "").casefold()
    if not database.startswith("onlinemini_test_"):
        pytest.fail(
            "refusing to run integration tests unless the database name starts "
            "with 'onlinemini_test_'"
        )
    return value


@pytest.fixture(scope="session")
def migrated_database_url() -> str:
    """Upgrade only the explicitly named disposable integration database."""

    value = _integration_url()
    environment = os.environ.copy()
    environment["DATABASE_URL"] = value
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=PROJECT_ROOT,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )
    return value


@pytest.fixture
async def session(migrated_database_url: str) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(migrated_database_url, pool_pre_ping=True)
    connection = await engine.connect()
    transaction = await connection.begin()
    factory = async_sessionmaker(bind=connection, expire_on_commit=False)
    current_session = factory()
    try:
        yield current_session
    finally:
        await current_session.close()
        if transaction.is_active:
            await transaction.rollback()
        await connection.close()
        await engine.dispose()


@pytest.fixture
def clock_and_settings(monkeypatch: pytest.MonkeyPatch) -> tuple[FrozenClock, Settings]:
    clock = FrozenClock(datetime(2026, 7, 12, 1, 0, tzinfo=UTC))
    settings = Settings(
        database_url=SecretStr(
            os.getenv(
                "TEST_DATABASE_URL",
                "postgresql+asyncpg://ignored:ignored@localhost/onlinemini_test_skipped",
            )
        ),
        external_cooperation_enabled=True,
        external_cooperation_app_id=APP_ID,
        external_cooperation_app_secret=SecretStr(
            "integration-secret-that-is-longer-than-thirty-two-bytes"
        ),
        external_callback_allowed_hosts="callback.example.test",
        daily_history_initial_delay_minutes=60,
        daily_history_refresh_interval_minutes=60,
        daily_history_no_match_confirmations=2,
        daily_history_negative_delay_hours=24,
        daily_history_settlement_deadline_hours=48,
    )

    for module_name in (
        "app.services.activities",
        "app.services.external_cooperation",
        "app.services.external_results",
        "app.services.history",
        "app.services.retention",
        "app.services.settlement",
    ):
        monkeypatch.setattr(f"{module_name}.get_settings", lambda: settings)
        monkeypatch.setattr(f"{module_name}.now_utc", clock.now)
    return clock, settings


def _claimed_payload(
    *,
    event_id: str,
    external_activity_id: str,
    cooperation_id: str,
    kol_id: str,
    douyin_account: str,
    goods_id: str,
    start_date: date = date(2026, 7, 9),
    end_date: date = date(2026, 7, 10),
    listen_duration_days: int | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "eventId": event_id,
        "eventType": "CLAIMED",
        "externalActivityId": external_activity_id,
        "cooperationId": cooperation_id,
        "kolId": kol_id,
        "douyinAccount": douyin_account,
        "goodsId": goods_id,
        "verificationStartDate": start_date.isoformat(),
        "verificationEndDate": end_date.isoformat(),
        "timezone": "Asia/Shanghai",
        "claimedAt": "2026-07-12T09:00:00+08:00",
        "callbackUrl": CALLBACK_URL,
    }
    if listen_duration_days is not None:
        payload["listenDurationDays"] = listen_duration_days
    return payload


async def _accept_event(
    session: AsyncSession,
    payload: dict[str, Any],
    *,
    nonce_suffix: str,
) -> tuple[ExternalInboundEvent, bool]:
    event = EVENT_ADAPTER.validate_python(payload)
    body = repr(sorted(payload.items())).encode()
    context = ExternalHmacContext(
        app_id=APP_ID,
        timestamp=1_784_000_000,
        nonce=f"nonce-{nonce_suffix}-integration",
        signature="a" * 64,
        body_sha256=hashlib.sha256(body).hexdigest(),
    )
    nonce = await claim_request_nonce(session, context)
    receipt, replay = await process_external_event(
        session,
        event=event,
        context=context,
        nonce=nonce,
    )
    await session.flush()
    return receipt, replay


async def _task(
    session: AsyncSession, cooperation_id: str, kol_id: str
) -> ExternalCooperationTask:
    task = await session.scalar(
        select(ExternalCooperationTask).where(
            ExternalCooperationTask.app_id == APP_ID,
            ExternalCooperationTask.cooperation_id == cooperation_id,
            ExternalCooperationTask.kol_id == kol_id,
        )
    )
    assert task is not None
    return task


async def _scan_for_member(
    session: AsyncSession, member_id: str
) -> tuple[HistoryProductScan, HistoryScanConsumer]:
    row = (
        await session.execute(
            select(HistoryProductScan, HistoryScanConsumer)
            .join(
                HistoryScanConsumer,
                HistoryScanConsumer.scan_id == HistoryProductScan.id,
            )
            .where(HistoryScanConsumer.activity_member_id == member_id)
        )
    ).one()
    return row[0], row[1]


async def _add_observation(
    session: AsyncSession,
    *,
    scan: HistoryProductScan,
    product_id: str,
    captured_at: datetime,
    quality: DataQuality,
) -> HistoryProductObservation:
    page = HistoryProductScanPage(
        scan_id=scan.id,
        attempt_generation=scan.lease_generation,
        page_number=1,
        record_count=1,
        reported_total_pages=1,
        response_sha256=hashlib.sha256(f"{scan.id}:{product_id}".encode()).hexdigest(),
        captured_at=captured_at,
    )
    session.add(page)
    await session.flush()
    lower = datetime.combine(scan.query_start_date, datetime.min.time(), tzinfo=UTC)
    upper = datetime.combine(scan.query_end_date, datetime.max.time(), tzinfo=UTC)
    observation = HistoryProductObservation(
        scan_id=scan.id,
        page_id=page.id,
        influencer_id=scan.influencer_id,
        source_observation_id=f"integration:{scan.id}:{product_id}:{quality.value}",
        product_id=product_id,
        title="PostgreSQL integration evidence",
        query_start_date=scan.query_start_date,
        query_end_date=scan.query_end_date,
        evidence_lower_at=lower,
        evidence_upper_at=upper,
        temporal_precision="WINDOW",
        captured_at=captured_at,
        received_at=captured_at,
        data_quality=quality,
        raw_summary={"source": "integration-test"},
    )
    session.add(observation)
    await session.flush()
    return observation


@pytest.mark.asyncio
async def test_claims_group_members_and_share_influencer_and_scan(
    session: AsyncSession,
    clock_and_settings: tuple[FrozenClock, Settings],
) -> None:
    del clock_and_settings
    first, _ = await _accept_event(
        session,
        _claimed_payload(
            event_id="evt-group-a",
            external_activity_id="activity-grouped",
            cooperation_id="coop-group-a",
            kol_id="kol-group-a",
            douyin_account="dy_shared_account",
            goods_id=PRODUCT_A,
        ),
        nonce_suffix="group-a",
    )
    second, _ = await _accept_event(
        session,
        _claimed_payload(
            event_id="evt-group-b",
            external_activity_id="activity-grouped",
            cooperation_id="coop-group-b",
            kol_id="kol-group-b",
            douyin_account="dy_second_account",
            goods_id=PRODUCT_A,
        ),
        nonce_suffix="group-b",
    )
    third, _ = await _accept_event(
        session,
        _claimed_payload(
            event_id="evt-shared-scan",
            external_activity_id="activity-other-product",
            cooperation_id="coop-shared-scan",
            kol_id="kol-shared-scan",
            douyin_account="dy_shared_account",
            goods_id=PRODUCT_B,
        ),
        nonce_suffix="shared-scan",
    )

    assert first.cooperation_task_id != second.cooperation_task_id
    assert third.cooperation_task_id is not None
    assert await session.scalar(select(func.count()).select_from(Activity)) == 2
    assert await session.scalar(select(func.count()).select_from(ExternalActivityMapping)) == 2
    assert await session.scalar(select(func.count()).select_from(ActivityMember)) == 3
    assert await session.scalar(select(func.count()).select_from(Influencer)) == 2
    assert await session.scalar(select(func.count()).select_from(HistoryProductScan)) == 2
    assert await session.scalar(select(func.count()).select_from(HistoryScanConsumer)) == 3

    shared_influencer = await session.scalar(
        select(Influencer).where(
            Influencer.douyin_account_normalized == "dy_shared_account"
        )
    )
    assert shared_influencer is not None
    shared_scan = await session.scalar(
        select(HistoryProductScan).where(
            HistoryProductScan.influencer_id == shared_influencer.id
        )
    )
    assert shared_scan is not None
    consumers = list(
        await session.scalars(
            select(HistoryScanConsumer).where(
                HistoryScanConsumer.scan_id == shared_scan.id
            )
        )
    )
    assert {consumer.target_product_id for consumer in consumers} == {
        PRODUCT_A,
        PRODUCT_B,
    }
    assert all(isinstance(consumer.target_product_id, str) for consumer in consumers)


@pytest.mark.asyncio
async def test_event_idempotency_conflicts_extension_and_cancellation(
    session: AsyncSession,
    clock_and_settings: tuple[FrozenClock, Settings],
) -> None:
    clock, _ = clock_and_settings
    clock.current = datetime(2026, 7, 14, 1, 0, tzinfo=UTC)
    claimed = _claimed_payload(
        event_id="evt-idempotent",
        external_activity_id="activity-future",
        cooperation_id="coop-future",
        kol_id="kol-future",
        douyin_account="dy_future",
        goods_id=PRODUCT_A,
        start_date=date(2026, 7, 15),
        end_date=date(2026, 7, 16),
        listen_duration_days=3,
    )
    receipt, replay = await _accept_event(session, claimed, nonce_suffix="idempotent-a")
    replayed, was_replay = await _accept_event(
        session, claimed, nonce_suffix="idempotent-b"
    )
    assert replay is False
    assert was_replay is True
    assert replayed.id == receipt.id

    changed_same_event = dict(claimed)
    changed_same_event["goodsId"] = PRODUCT_B
    with pytest.raises(Conflict, match="eventId was already used"):
        await _accept_event(
            session,
            changed_same_event,
            nonce_suffix="idempotent-conflict",
        )

    compatible_retry = dict(claimed)
    compatible_retry["eventId"] = "evt-idempotent-compatible"
    compatible_retry["listenDurationDays"] = 30
    compatible_receipt, compatible_replay = await _accept_event(
        session,
        compatible_retry,
        nonce_suffix="idempotent-compatible",
    )
    assert compatible_replay is False
    assert compatible_receipt.cooperation_task_id == receipt.cooperation_task_id

    immutable_conflict = dict(claimed)
    immutable_conflict["eventId"] = "evt-business-conflict"
    immutable_conflict["goodsId"] = PRODUCT_B
    with pytest.raises(Conflict, match="different immutable data"):
        await _accept_event(
            session,
            immutable_conflict,
            nonce_suffix="business-conflict",
        )

    await _accept_event(
        session,
        {
            "eventId": "evt-window-extended",
            "eventType": "WINDOW_EXTENDED",
            "externalActivityId": "activity-future",
            "verificationEndDate": "2026-07-18",
            "extendedAt": "2026-07-14T10:00:00+08:00",
            "reason": "partner extended the campaign",
        },
        nonce_suffix="window-extended",
    )
    task = await _task(session, "coop-future", "kol-future")
    mapping = await session.get(ExternalActivityMapping, task.activity_mapping_id)
    assert mapping is not None
    assert task.verification_end_date == date(2026, 7, 18)
    assert mapping.verification_end_date == date(2026, 7, 18)

    await _accept_event(
        session,
        {
            "eventId": "evt-cancelled",
            "eventType": "CANCELLED",
            "externalActivityId": "activity-future",
            "cooperationId": "coop-future",
            "kolId": "kol-future",
            "cancelledAt": "2026-07-14T11:00:00+08:00",
            "reason": "partner cancelled before verification",
        },
        nonce_suffix="cancelled",
    )
    result = await session.scalar(
        select(ExternalCooperationResult).where(
            ExternalCooperationResult.cooperation_task_id == task.id
        )
    )
    assert task.status == ExternalCooperationStatus.CANCELLED
    assert result is not None
    assert result.result == ExternalResult.CANCELLED
    assert result.event_type == ExternalResultEventType.RESULT_FINALIZED


@pytest.mark.asyncio
async def test_complete_negative_partial_unresolved_and_versioned_correction(
    session: AsyncSession,
    clock_and_settings: tuple[FrozenClock, Settings],
) -> None:
    clock, _ = clock_and_settings
    specifications = (
        ("positive", "dy_positive"),
        ("negative", "dy_negative"),
        ("partial", "dy_partial"),
        ("cancel", "dy_cancel"),
    )
    tasks: dict[str, ExternalCooperationTask] = {}
    for suffix, account in specifications:
        await _accept_event(
            session,
            _claimed_payload(
                event_id=f"evt-result-{suffix}",
                external_activity_id="activity-results",
                cooperation_id=f"coop-{suffix}",
                kol_id=f"kol-{suffix}",
                douyin_account=account,
                goods_id=PRODUCT_A,
            ),
            nonce_suffix=f"result-{suffix}",
        )
        tasks[suffix] = await _task(session, f"coop-{suffix}", f"kol-{suffix}")

    positive_scan, positive_consumer = await _scan_for_member(
        session, tasks["positive"].activity_member_id or ""
    )
    positive_scan.status = HistoryScanStatus.PARTIAL
    positive_scan.is_complete = False
    positive_scan.finished_at = clock.current
    await _add_observation(
        session,
        scan=positive_scan,
        product_id=PRODUCT_A,
        captured_at=clock.current,
        quality=DataQuality.DEGRADED,
    )
    await evaluate_scan_consumers(session, positive_scan.id)

    negative_scan, negative_consumer = await _scan_for_member(
        session, tasks["negative"].activity_member_id or ""
    )
    negative_scan.status = HistoryScanStatus.SUCCEEDED
    negative_scan.is_complete = True
    negative_scan.complete_attempt_count = 2
    negative_scan.finished_at = clock.current
    await evaluate_scan_consumers(session, negative_scan.id)

    partial_scan, partial_consumer = await _scan_for_member(
        session, tasks["partial"].activity_member_id or ""
    )
    partial_scan.status = HistoryScanStatus.PARTIAL
    partial_scan.is_complete = False
    partial_scan.finished_at = clock.current
    await evaluate_scan_consumers(session, partial_scan.id)

    await _accept_event(
        session,
        {
            "eventId": "evt-result-cancelled",
            "eventType": "CANCELLED",
            "externalActivityId": "activity-results",
            "cooperationId": "coop-cancel",
            "kolId": "kol-cancel",
            "cancelledAt": "2026-07-12T09:15:00+08:00",
            "reason": "partner withdrew the cooperation",
        },
        nonce_suffix="result-cancelled",
    )
    await session.flush()

    positive_member = await session.get(ActivityMember, tasks["positive"].activity_member_id)
    negative_member = await session.get(ActivityMember, tasks["negative"].activity_member_id)
    partial_member = await session.get(ActivityMember, tasks["partial"].activity_member_id)
    assert positive_member is not None
    assert negative_member is not None
    assert partial_member is not None
    assert positive_member.status == MemberStatus.COMPLETED
    assert positive_member.data_quality == DataQuality.DEGRADED
    assert positive_consumer.status == HistoryConsumerStatus.MATCHED
    assert negative_member.status == MemberStatus.NOT_COMPLETED
    assert negative_consumer.status == HistoryConsumerStatus.NO_MATCH
    assert partial_member.status == MemberStatus.VERIFYING
    assert partial_member.data_quality == DataQuality.DEGRADED
    assert partial_consumer.status == HistoryConsumerStatus.INCOMPLETE

    positive_result = await session.scalar(
        select(ExternalCooperationResult).where(
            ExternalCooperationResult.cooperation_task_id == tasks["positive"].id
        )
    )
    assert positive_result is not None
    assert positive_result.result == ExternalResult.COMPLETED
    assert positive_result.data_quality == DataQuality.DEGRADED
    assert positive_result.evidence_date is None

    positive_scan.lease_generation += 1
    positive_scan.status = HistoryScanStatus.SUCCEEDED
    positive_scan.is_complete = True
    positive_scan.complete_attempt_count = 1
    positive_scan.finished_at = clock.current + timedelta(hours=1)
    await _add_observation(
        session,
        scan=positive_scan,
        product_id=PRODUCT_A,
        captured_at=clock.current + timedelta(hours=1),
        quality=DataQuality.GOOD,
    )
    await evaluate_scan_consumers(session, positive_scan.id)
    upgraded_positive = list(
        await session.scalars(
            select(ExternalCooperationResult)
            .where(
                ExternalCooperationResult.cooperation_task_id == tasks["positive"].id
            )
            .order_by(ExternalCooperationResult.result_version)
        )
    )
    assert [item.data_quality for item in upgraded_positive] == [
        DataQuality.DEGRADED,
        DataQuality.GOOD,
    ]
    assert upgraded_positive[1].event_type == ExternalResultEventType.RESULT_CORRECTED

    mapping = await session.get(
        ExternalActivityMapping, tasks["partial"].activity_mapping_id
    )
    assert mapping is not None
    activity = await session.get(Activity, mapping.activity_id)
    assert activity is not None
    clock.current = activity.end_at + timedelta(hours=49)
    changed = await reconcile_expired_finished_daily_activity(session, activity.id)
    assert changed == 1
    assert partial_member.status == MemberStatus.UNRESOLVED

    credential = ApiCredential(
        name="integration-adjudicator",
        key_prefix="integration-key",
        secret_hash="unused-in-service-level-integration-test",
        scopes=["ops:adjudicate"],
    )
    session.add(credential)
    await session.flush()
    await adjudicate(
        session,
        negative_member.id,
        AdjudicationDecision.COMPLETED,
        "operator confirmed external evidence",
        ActorContext(api_credential_id=credential.id),
    )
    await session.flush()

    corrected = list(
        await session.scalars(
            select(ExternalCooperationResult)
            .where(
                ExternalCooperationResult.cooperation_task_id == tasks["negative"].id
            )
            .order_by(ExternalCooperationResult.result_version)
        )
    )
    assert [item.result_version for item in corrected] == [1, 2]
    assert [item.result for item in corrected] == [
        ExternalResult.NOT_COMPLETED,
        ExternalResult.COMPLETED,
    ]
    assert corrected[0].event_type == ExternalResultEventType.RESULT_FINALIZED
    assert corrected[1].event_type == ExternalResultEventType.RESULT_CORRECTED
    assert corrected[1].corrects_result_id == corrected[0].id

    latest_results = (
        await session.execute(
            select(
                ExternalCooperationTask.cooperation_id,
                ExternalCooperationResult.result,
            )
            .join(
                ExternalCooperationResult,
                ExternalCooperationResult.cooperation_task_id
                == ExternalCooperationTask.id,
            )
            .where(
                ExternalCooperationResult.result_version
                == ExternalCooperationTask.current_result_version
            )
        )
    ).all()
    assert dict(latest_results) == {
        "coop-positive": ExternalResult.COMPLETED,
        "coop-negative": ExternalResult.COMPLETED,
        "coop-partial": ExternalResult.UNRESOLVED,
        "coop-cancel": ExternalResult.CANCELLED,
    }
    assert await session.scalar(select(func.count()).select_from(ExternalCallbackDelivery)) == 6


@pytest.mark.asyncio
async def test_late_claim_reopens_finished_activity_then_becomes_unresolved_after_48h(
    session: AsyncSession,
    clock_and_settings: tuple[FrozenClock, Settings],
) -> None:
    clock, _ = clock_and_settings
    await _accept_event(
        session,
        _claimed_payload(
            event_id="evt-late-initial",
            external_activity_id="activity-late",
            cooperation_id="coop-late-initial",
            kol_id="kol-late-initial",
            douyin_account="dy_late_initial",
            goods_id=PRODUCT_A,
        ),
        nonce_suffix="late-initial",
    )
    initial = await _task(session, "coop-late-initial", "kol-late-initial")
    mapping = await session.get(ExternalActivityMapping, initial.activity_mapping_id)
    assert mapping is not None
    activity = await session.get(Activity, mapping.activity_id)
    initial_member = await session.get(ActivityMember, initial.activity_member_id)
    assert activity is not None
    assert initial_member is not None

    initial_member.status = MemberStatus.COMPLETED
    initial_member.status_reason = "TEST_EXISTING_TERMINAL_MEMBER"
    activity.status = ActivityStatus.FINISHED
    activity.finished_at = clock.current
    await session.flush()

    within_deadline, _ = await _accept_event(
        session,
        _claimed_payload(
            event_id="evt-late-within",
            external_activity_id="activity-late",
            cooperation_id="coop-late-within",
            kol_id="kol-late-within",
            douyin_account="dy_late_within",
            goods_id=PRODUCT_A,
        ),
        nonce_suffix="late-within",
    )
    within_task = await _task(session, "coop-late-within", "kol-late-within")
    within_member = await session.get(ActivityMember, within_task.activity_member_id)
    assert within_deadline.cooperation_task_id == within_task.id
    assert activity.status == ActivityStatus.SETTLING
    assert activity.finished_at is None
    assert within_member is not None
    assert within_member.status == MemberStatus.VERIFYING

    activity.status = ActivityStatus.FINISHED
    activity.finished_at = clock.current
    clock.current = activity.end_at + timedelta(hours=49)
    after_deadline, _ = await _accept_event(
        session,
        _claimed_payload(
            event_id="evt-late-after",
            external_activity_id="activity-late",
            cooperation_id="coop-late-after",
            kol_id="kol-late-after",
            douyin_account="dy_late_after",
            goods_id=PRODUCT_A,
        ),
        nonce_suffix="late-after",
    )
    after_task = await _task(session, "coop-late-after", "kol-late-after")
    after_member = await session.get(ActivityMember, after_task.activity_member_id)
    after_result = await session.scalar(
        select(ExternalCooperationResult).where(
            ExternalCooperationResult.cooperation_task_id == after_task.id
        )
    )
    assert after_deadline.cooperation_task_id == after_task.id
    assert activity.status == ActivityStatus.FINISHED
    assert after_member is not None
    assert after_member.status == MemberStatus.UNRESOLVED
    assert after_member.status_reason == "LATE_CLAIM_AFTER_SETTLEMENT_DEADLINE"
    assert after_task.status == ExternalCooperationStatus.UNRESOLVED
    assert after_result is not None
    assert after_result.result == ExternalResult.UNRESOLVED
    assert after_result.reason_code == "DATA_UNRESOLVED"


@pytest.mark.asyncio
@pytest.mark.load
@pytest.mark.skipif(
    os.getenv("RUN_LOAD_TEST") != "1",
    reason="set RUN_LOAD_TEST=1 to execute the 2,000-task capacity test",
)
async def test_2000_tasks_share_100_scans_and_materialize_all_callbacks(
    session: AsyncSession,
    clock_and_settings: tuple[FrozenClock, Settings],
) -> None:
    """Exercise the complete shared-scan/result/callback persistence path at capacity."""

    clock, settings = clock_and_settings
    clock.current = datetime(2026, 7, 14, 1, 0, tzinfo=UTC)
    start_date = date(2026, 7, 15)
    end_date = date(2026, 7, 16)
    activity_products = [PRODUCT_A] + [
        str(3_790_843_536_421_814_430 + offset) for offset in range(1, 20)
    ]

    for activity_index, product_id in enumerate(activity_products):
        for influencer_index in range(100):
            await _accept_event(
                session,
                _claimed_payload(
                    event_id=f"evt-load-{activity_index:02d}-{influencer_index:03d}",
                    external_activity_id=f"activity-load-{activity_index:02d}",
                    cooperation_id=f"coop-load-{activity_index:02d}-{influencer_index:03d}",
                    kol_id=f"kol-load-{influencer_index:03d}",
                    douyin_account=f"dy_load_{influencer_index:03d}",
                    goods_id=product_id,
                    start_date=start_date,
                    end_date=end_date,
                ),
                nonce_suffix=f"load-{activity_index:02d}-{influencer_index:03d}",
            )

    assert await session.scalar(select(func.count()).select_from(Activity)) == 20
    assert await session.scalar(select(func.count()).select_from(Influencer)) == 100
    assert (
        await session.scalar(select(func.count()).select_from(ExternalCooperationTask))
        == 2_000
    )
    assert await session.scalar(select(func.count()).select_from(HistoryProductScan)) == 0

    activities = list(await session.scalars(select(Activity).order_by(Activity.product_id)))
    clock.current = max(activity.end_at for activity in activities) + timedelta(hours=25)
    for activity in activities:
        activity.status = ActivityStatus.SETTLING
        activity.settling_deadline_at = activity.end_at + timedelta(
            hours=settings.daily_history_settlement_deadline_hours
        )
        await request_activity_history_scans(
            session,
            activity.id,
            include_recent_7d=False,
            retry_incomplete=True,
            page_size=settings.chanmama_history_page_size,
        )
    await session.flush()

    scans = list(await session.scalars(select(HistoryProductScan)))
    assert len(scans) == 100
    assert await session.scalar(select(func.count()).select_from(HistoryScanConsumer)) == 2_000

    for scan in scans:
        scan.status = HistoryScanStatus.SUCCEEDED
        scan.is_complete = True
        scan.complete_attempt_count = 2
        scan.finished_at = clock.current
        await _add_observation(
            session,
            scan=scan,
            product_id=PRODUCT_A,
            captured_at=clock.current,
            quality=DataQuality.GOOD,
        )
        changed = await evaluate_scan_consumers(session, scan.id)
        assert changed == 20
    await session.flush()

    status_counts = dict(
        (
            await session.execute(
                select(ActivityMember.status, func.count())
                .group_by(ActivityMember.status)
                .order_by(ActivityMember.status)
            )
        ).all()
    )
    assert status_counts == {
        MemberStatus.COMPLETED: 100,
        MemberStatus.NOT_COMPLETED: 1_900,
    }
    assert (
        await session.scalar(select(func.count()).select_from(ExternalCooperationResult))
        == 2_000
    )
    assert (
        await session.scalar(select(func.count()).select_from(ExternalCallbackDelivery))
        == 2_000
    )
    assert (
        await session.scalar(
            select(func.count())
            .select_from(ExternalCooperationTask)
            .where(ExternalCooperationTask.current_result_version == 1)
        )
        == 2_000
    )

    claimed = await claim_callback_deliveries(
        session,
        worker_id="integration-load-callback-worker",
        limit=2_000,
    )
    assert len(claimed) == 2_000
    assert len({delivery.id for delivery, _attempt in claimed}) == 2_000
    assert all(
        delivery.status == ExternalCallbackStatus.IN_FLIGHT
        and delivery.lease_owner == "integration-load-callback-worker"
        for delivery, _attempt in claimed
    )


@pytest.mark.asyncio
async def test_retention_prunes_a_complete_three_year_old_business_graph(
    session: AsyncSession,
    clock_and_settings: tuple[FrozenClock, Settings],
) -> None:
    clock, _ = clock_and_settings
    await _accept_event(
        session,
        _claimed_payload(
            event_id="evt-retention-claim",
            external_activity_id="activity-retention",
            cooperation_id="coop-retention",
            kol_id="kol-retention",
            douyin_account="dy_retention",
            goods_id=PRODUCT_A,
        ),
        nonce_suffix="retention-claim",
    )
    await _accept_event(
        session,
        {
            "eventId": "evt-retention-cancel",
            "eventType": "CANCELLED",
            "externalActivityId": "activity-retention",
            "cooperationId": "coop-retention",
            "kolId": "kol-retention",
            "cancelledAt": "2026-07-12T09:00:00+08:00",
            "reason": "retention integration terminal event",
        },
        nonce_suffix="retention-cancel",
    )
    task = await _task(session, "coop-retention", "kol-retention")
    mapping = await session.get(ExternalActivityMapping, task.activity_mapping_id)
    assert mapping is not None
    activity = await session.get(Activity, mapping.activity_id)
    assert activity is not None
    old = clock.current - timedelta(days=1096)
    activity.status = ActivityStatus.FINISHED
    activity.finished_at = old
    activity.updated_at = old
    mapping.created_at = old
    mapping.updated_at = old
    task.created_at = old
    task.updated_at = old
    task.last_result_at = old
    events = list(
        await session.scalars(
            select(ExternalInboundEvent).where(
                ExternalInboundEvent.activity_mapping_id == mapping.id
            )
        )
    )
    for event in events:
        event.received_at = old
        event.processed_at = old
    results = list(
        await session.scalars(
            select(ExternalCooperationResult).where(
                ExternalCooperationResult.cooperation_task_id == task.id
            )
        )
    )
    assert results
    for result in results:
        result.created_at = old
        result.verified_at = old
    deliveries = list(
        await session.scalars(
            select(ExternalCallbackDelivery).where(
                ExternalCallbackDelivery.cooperation_task_id == task.id
            )
        )
    )
    assert deliveries
    for delivery in deliveries:
        delivery.status = ExternalCallbackStatus.DELIVERED
        delivery.created_at = old
        delivery.updated_at = old
        delivery.next_attempt_at = old
        delivery.delivered_at = old
    await session.flush()

    counts = await enforce_retention(session)

    assert counts["business_graphs_deleted"] == 1
    assert counts["business_tasks_deleted"] == 1
    assert await session.scalar(select(func.count()).select_from(Activity)) == 0
    assert await session.scalar(select(func.count()).select_from(ExternalActivityMapping)) == 0
    assert await session.scalar(select(func.count()).select_from(ExternalCooperationTask)) == 0
    assert await session.scalar(select(func.count()).select_from(ExternalCooperationResult)) == 0
    assert await session.scalar(select(func.count()).select_from(ExternalCallbackDelivery)) == 0
    assert await session.scalar(select(func.count()).select_from(HistoryProductScan)) == 0
    assert await session.scalar(select(func.count()).select_from(Influencer)) == 0

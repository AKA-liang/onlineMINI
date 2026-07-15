import pytest

from app.enums import ActivityStatus, MemberStatus
from app.models import Base
from app.services.events import ActorContext

EXPECTED_TABLES = {
    "activities",
    "activity_members",
    "api_credentials",
    "audit_logs",
    "external_activity_mappings",
    "external_callback_attempts",
    "external_callback_deliveries",
    "external_cooperation_results",
    "external_cooperation_tasks",
    "external_inbound_events",
    "external_request_nonces",
    "history_product_observations",
    "history_product_scan_pages",
    "history_product_scans",
    "history_scan_consumers",
    "idempotency_records",
    "influencer_identities",
    "influencers",
    "manual_adjudications",
}


def test_api_only_baseline_contains_only_retained_business_tables() -> None:
    assert set(Base.metadata.tables) == EXPECTED_TABLES

    removed = {
        "users",
        "gateways",
        "devices",
        "monitor_assignments",
        "live_status_observations",
        "live_sessions",
        "monitoring_gaps",
        "collection_jobs",
        "product_observations",
        "activity_matches",
        "imports",
        "import_rows",
        "outbox_events",
    }
    assert removed.isdisjoint(Base.metadata.tables)


def test_api_only_state_enums_have_no_legacy_realtime_states() -> None:
    assert {value.value for value in ActivityStatus} == {
        "SCHEDULED",
        "ACTIVE",
        "SETTLING",
        "FINISHED",
        "CANCELLED",
    }
    assert {value.value for value in MemberStatus} == {
        "PENDING",
        "VERIFYING",
        "COMPLETED",
        "NOT_COMPLETED",
        "UNRESOLVED",
        "CANCELLED",
        "EXEMPT",
    }


def test_actor_context_requires_exactly_one_identity() -> None:
    assert ActorContext(api_credential_id="credential-id").fingerprint == (
        "credential:credential-id"
    )
    assert ActorContext(external_app_id="partner-app").fingerprint == "external:partner-app"
    assert ActorContext(system_actor="bootstrap").fingerprint == "system:bootstrap"

    with pytest.raises(ValueError, match="exactly one"):
        ActorContext()
    with pytest.raises(ValueError, match="exactly one"):
        ActorContext(api_credential_id="credential-id", system_actor="bootstrap")


def test_history_page_has_no_object_storage_pointer() -> None:
    columns = Base.metadata.tables["history_product_scan_pages"].c
    assert "raw_object_key" not in columns

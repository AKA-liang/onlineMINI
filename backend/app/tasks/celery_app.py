from celery import Celery  # type: ignore[import-untyped]

from app.config import get_settings

settings = get_settings()
celery_app = Celery(
    "onlinemini",
    broker=settings.celery_broker_url.get_secret_value(),
    backend=settings.celery_result_backend.get_secret_value(),
    include=[
        "app.tasks.maintenance",
        "app.tasks.history",
        "app.tasks.external",
    ],
)
celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # PostgreSQL stores every business fact and retry state. Periodic task
    # return values have no consumer, so persisting them in Redis would create
    # tens of thousands of useless result keys per day.
    task_ignore_result=True,
    result_expires=3600,
    worker_prefetch_multiplier=1,
    timezone="UTC",
    enable_utc=True,
    beat_schedule={
        "advance-activity-states": {
            "task": "onlinemini.advance_activity_states",
            "schedule": 10.0,
        },
        "reconcile-external-results": {
            "task": "onlinemini.reconcile_external_results",
            "schedule": 30.0,
        },
        "dispatch-external-callbacks": {
            "task": "onlinemini.dispatch_external_callbacks",
            "schedule": 10.0,
        },
        "purge-external-nonces": {
            "task": "onlinemini.purge_external_nonces",
            "schedule": 600.0,
        },
        "enqueue-history-scans": {
            "task": "onlinemini.enqueue_history_scans",
            "schedule": 15.0,
        },
        "recover-expired-history-scan-leases": {
            "task": "onlinemini.recover_expired_history_scan_leases",
            "schedule": settings.chanmama_history_lease_recovery_interval_seconds,
        },
        "ensure-history-fallbacks": {
            "task": "onlinemini.ensure_history_fallbacks",
            "schedule": 300.0,
        },
        "enforce-retention": {
            "task": "onlinemini.enforce_retention",
            "schedule": 86400.0,
        },
    },
)

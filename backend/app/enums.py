from enum import StrEnum


class ActivityStatus(StrEnum):
    SCHEDULED = "SCHEDULED"
    ACTIVE = "ACTIVE"
    SETTLING = "SETTLING"
    FINISHED = "FINISHED"
    CANCELLED = "CANCELLED"


class MemberStatus(StrEnum):
    PENDING = "PENDING"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    NOT_COMPLETED = "NOT_COMPLETED"
    UNRESOLVED = "UNRESOLVED"
    CANCELLED = "CANCELLED"
    EXEMPT = "EXEMPT"


class DataQuality(StrEnum):
    GOOD = "GOOD"
    DEGRADED = "DEGRADED"


class Provider(StrEnum):
    DOUYIN = "DOUYIN"
    CHANMAMA = "CHANMAMA"


class IdentityKind(StrEnum):
    DOUYIN_ACCOUNT = "DOUYIN_ACCOUNT"
    SEC_UID = "SEC_UID"
    USER_ID = "USER_ID"
    CHANMAMA_AUTHOR_ID = "CHANMAMA_AUTHOR_ID"


class HistoryScanStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    RETRY = "RETRY"
    SUCCEEDED = "SUCCEEDED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class HistoryScanScope(StrEnum):
    RECENT_7D = "RECENT_7D"
    ACTIVITY_DATES = "ACTIVITY_DATES"


class HistoryConsumerStatus(StrEnum):
    WAITING = "WAITING"
    MATCHED = "MATCHED"
    NO_MATCH = "NO_MATCH"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    INCOMPLETE = "INCOMPLETE"
    CANCELLED = "CANCELLED"


class AdjudicationDecision(StrEnum):
    COMPLETED = "COMPLETED"
    NOT_COMPLETED = "NOT_COMPLETED"
    EXEMPT = "EXEMPT"


class ExternalInboundEventType(StrEnum):
    CLAIMED = "CLAIMED"
    CANCELLED = "CANCELLED"
    WINDOW_EXTENDED = "WINDOW_EXTENDED"


class ExternalInboundEventStatus(StrEnum):
    RECEIVED = "RECEIVED"
    APPLIED = "APPLIED"
    FAILED = "FAILED"


class ExternalCooperationStatus(StrEnum):
    RECEIVED = "RECEIVED"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    NOT_COMPLETED = "NOT_COMPLETED"
    UNRESOLVED = "UNRESOLVED"
    CANCELLED = "CANCELLED"


class ExternalResult(StrEnum):
    COMPLETED = "COMPLETED"
    NOT_COMPLETED = "NOT_COMPLETED"
    UNRESOLVED = "UNRESOLVED"
    CANCELLED = "CANCELLED"


class ExternalResultEventType(StrEnum):
    RESULT_FINALIZED = "RESULT_FINALIZED"
    RESULT_CORRECTED = "RESULT_CORRECTED"


class ExternalCallbackStatus(StrEnum):
    PENDING = "PENDING"
    IN_FLIGHT = "IN_FLIGHT"
    RETRY = "RETRY"
    DELIVERED = "DELIVERED"
    DEAD = "DEAD"


class ExternalCallbackAttemptTrigger(StrEnum):
    AUTOMATIC = "AUTOMATIC"
    MANUAL_REPLAY = "MANUAL_REPLAY"


class ExternalCallbackAttemptOutcome(StrEnum):
    DELIVERED = "DELIVERED"
    RETRYABLE_FAILURE = "RETRYABLE_FAILURE"
    PERMANENT_FAILURE = "PERMANENT_FAILURE"

class ServiceError(RuntimeError):
    status_code = 400


class NotFound(ServiceError):
    status_code = 404


class Conflict(ServiceError):
    status_code = 409


class StaleLease(Conflict):
    pass


class IdempotencyConflict(Conflict):
    pass

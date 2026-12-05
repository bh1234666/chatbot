"""Closed CMP-05 endpoint/model/QQ failures."""


class EndpointError(Exception):
    code = "ENDPOINT_ERROR"
    retryable = False


class ValidationError(EndpointError):
    code = "VALIDATION_ERROR"


class PermissionDenied(EndpointError):
    code = "FORBIDDEN"


class VersionConflict(EndpointError):
    code = "VERSION_CONFLICT"


class IdempotencyConflict(EndpointError):
    code = "IDEMPOTENCY_CONFLICT"


class CapabilityUnavailable(EndpointError):
    code = "CAPABILITY_UNAVAILABLE"
    retryable = True


class DependencyRejected(EndpointError):
    code = "DEPENDENCY_REJECTED"


class DependencyUnknown(EndpointError):
    code = "DEPENDENCY_OUTCOME_UNKNOWN"


class DeadlineExceeded(EndpointError):
    code = "DEADLINE_EXCEEDED"
    retryable = True


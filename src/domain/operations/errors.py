"""Closed CMP-02 domain failures."""


class OperationError(Exception):
    """Base operation-domain failure."""


class ValidationError(OperationError):
    pass


class PermissionDenied(OperationError):
    pass


class VersionConflict(OperationError):
    pass


class StateConflict(OperationError):
    pass


class IdempotencyConflict(OperationError):
    pass


class ReceiptConflict(OperationError):
    pass


class ProviderContractError(OperationError):
    pass

"""Closed failures raised by the CMP-04 tool-execution domain."""


class ToolExecutionError(Exception):
    code = "TOOL_EXECUTION_ERROR"


class ValidationError(ToolExecutionError):
    code = "VALIDATION_ERROR"


class PermissionDenied(ToolExecutionError):
    code = "FORBIDDEN"


class VersionConflict(ToolExecutionError):
    code = "VERSION_CONFLICT"


class IdempotencyConflict(ToolExecutionError):
    code = "IDEMPOTENCY_CONFLICT"


class StateConflict(ToolExecutionError):
    code = "STATE_CONFLICT"


class ProviderContractError(ToolExecutionError):
    code = "DEPENDENCY_CONTRACT_ERROR"


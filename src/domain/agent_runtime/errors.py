"""Closed V5-A domain errors; messages never carry protected payloads."""

from __future__ import annotations


class AgentRuntimeError(ValueError):
    """Base error for rejected runtime proposals and stale mutations."""


class ContractMismatch(AgentRuntimeError):
    pass


class StaleFence(AgentRuntimeError):
    pass


class PolicyDenied(AgentRuntimeError):
    pass


class ResourceLimit(AgentRuntimeError):
    pass


class UnknownEffectBlocked(AgentRuntimeError):
    pass


class InvalidTransition(AgentRuntimeError):
    pass

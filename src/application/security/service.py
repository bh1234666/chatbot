"""Atomic, idempotent command coordination through the CMP-10 ports."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable, Mapping

from src.domain.security import SecurityEvent, SecurityProjection, ValidationError, redact

from .ports import SecurityTransactionPort, SecurityUnitOfWorkPort, StructuredObservationPort


@dataclass(frozen=True, slots=True)
class SecurityCommit:
    response: Mapping[str, object]
    events: tuple[SecurityEvent, ...]
    projection: SecurityProjection | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.response, Mapping):
            raise ValidationError("command response must be a typed mapping")
        if not isinstance(self.events, tuple) or any(not isinstance(item, SecurityEvent) for item in self.events):
            raise ValidationError("events must be a tuple of SecurityEvent values")


class SecurityCommandService:
    """Commit effect, idempotency decision, events, and projection together."""

    def __init__(self, unit_of_work: SecurityUnitOfWorkPort,
                 observations: StructuredObservationPort | None = None) -> None:
        self._unit_of_work = unit_of_work
        self._observations = observations

    def execute(self, *, principal_id: str, idempotency_key: str, request_hash: str,
                effect: Callable[[SecurityTransactionPort], SecurityCommit]) -> Mapping[str, object]:
        with self._unit_of_work as transaction:
            prior = transaction.idempotent_response(
                principal_id=principal_id, key=idempotency_key, request_hash=request_hash)
            if prior is not None:
                return MappingProxyType(dict(prior))
            commit = effect(transaction)
            for event in commit.events:
                transaction.append_event(event)
            if commit.projection is not None:
                transaction.save_projection(commit.projection)
            transaction.put_idempotent_response(
                principal_id=principal_id, key=idempotency_key,
                request_hash=request_hash, response=commit.response)
        self._observe({"event": "security.command_committed", "principal_id": principal_id,
                       "event_count": len(commit.events)})
        return MappingProxyType(dict(commit.response))

    def _observe(self, fields: Mapping[str, object]) -> None:
        if self._observations is None:
            return
        safe = redact(fields)
        assert isinstance(safe, Mapping)
        self._observations.emit_log(safe)
        self._observations.increment_metric("security_commands", labels={"outcome": "committed"})

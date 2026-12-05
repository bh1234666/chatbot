"""Closed ports for authoritative raw-operation provenance.

Authority is a verified database fact.  Text, source references and prefixes are
deliberately absent from the authority decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class RawOperationIdentity:
    deployment_id: str
    owner_scope: str
    domain_id: str
    operation_id: str
    event_id: str
    execution_id: str
    event_sequence: int
    event_type: str
    correlation_id: str
    tool_id: str


@dataclass(frozen=True, slots=True)
class TrustedRawOperationOrigin:
    identity: RawOperationIdentity
    producer_id: str
    origin_version: int
    record_hash: str


class TrustedOriginError(RuntimeError):
    pass


class TrustedOriginPort(Protocol):
    def produce(self, identity: RawOperationIdentity) -> TrustedRawOperationOrigin: ...

    def verify(self, origin: TrustedRawOperationOrigin) -> None: ...

    def verify_source(self, *, deployment_id: str, owner_scope: str,
                      domain_id: str, operation_id: str) -> None: ...

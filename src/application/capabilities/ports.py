"""Owner ports for capability discovery and plugin invocation."""

from __future__ import annotations

from datetime import datetime
from typing import Mapping, Protocol

from src.domain.artifacts import (
    ArtifactRef, ArtifactSignal, GoalSpec, QualityReport, TransformationStep,
    TransformEffectResult,
)
from src.domain.capabilities import (
    CapabilityCatalogSnapshot, CapabilityManifest, CapabilityQuery, CapabilitySearchResult,
)


class CapabilityCatalogPort(Protocol):
    def snapshot(self, *, owner_scope: str) -> CapabilityCatalogSnapshot: ...
    def search(self, *, owner_scope: str, query: CapabilityQuery,
               snapshot_revision: str | None = None) -> CapabilitySearchResult: ...
    def get(self, *, owner_scope: str, capability_id: str, version: str,
            snapshot_revision: str | None = None) -> CapabilityManifest | None: ...


class CapabilityPluginPort(Protocol):
    @property
    def manifest(self) -> CapabilityManifest: ...

    def inspect(self, *, artifact: ArtifactRef, requested_signals: tuple[str, ...],
                content: bytes, deadline: datetime) -> tuple[ArtifactSignal, ...]: ...

    def transform(self, *, step: TransformationStep, inputs: tuple[ArtifactRef, ...],
                  contents: tuple[bytes, ...], deadline: datetime) -> TransformEffectResult: ...

    def verify(self, *, artifact: ArtifactRef, content: bytes, goal: GoalSpec,
               deadline: datetime) -> QualityReport: ...


class CapabilityPluginRegistryPort(Protocol):
    def plugin(self, *, capability_id: str, version: str) -> CapabilityPluginPort | None: ...
    def manifests(self) -> tuple[CapabilityManifest, ...]: ...


class CapabilityObservationPort(Protocol):
    def emit(self, fields: Mapping[str, str | int | bool]) -> None: ...

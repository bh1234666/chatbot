"""Deterministic no-network capability catalog and plugin registry adapters."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

from src.application.capabilities import CapabilityCatalogService, CapabilityPluginPort
from src.domain.capabilities import CapabilityCatalogSnapshot, CapabilityManifest, canonical_hash


class InMemoryCapabilityRegistry:
    def __init__(self, plugins: Iterable[CapabilityPluginPort], *,
                 catalog_revision: str = "catalog-v5") -> None:
        by_identity: dict[tuple[str, str], CapabilityPluginPort] = {}
        for plugin in plugins:
            key = (plugin.manifest.capability_id, plugin.manifest.version)
            if key in by_identity:
                raise ValueError("duplicate capability identity")
            by_identity[key] = plugin
        self._plugins = by_identity
        manifests = tuple(sorted((plugin.manifest for plugin in by_identity.values()),
                                 key=lambda item: item.identity))
        self._snapshot = CapabilityCatalogSnapshot(
            catalog_revision=catalog_revision, manifests=manifests,
            created_at=datetime.now(timezone.utc).isoformat(),
            snapshot_hash=canonical_hash([item.canonical_value() for item in manifests]))
        self.catalog = CapabilityCatalogService(self._snapshot)

    def plugin(self, *, capability_id: str, version: str) -> CapabilityPluginPort | None:
        return self._plugins.get((capability_id, version))

    def manifests(self) -> tuple[CapabilityManifest, ...]:
        return self._snapshot.manifests


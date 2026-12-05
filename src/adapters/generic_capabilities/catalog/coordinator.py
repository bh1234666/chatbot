"""Wiring-only catalog coordinator; it persists no authoritative state."""

from __future__ import annotations

from src.application.generic_capabilities.catalog import (
    CatalogApiHandlers, CatalogManagementService,
)

from .bindings import CatalogOwnerBindings, CatalogReadinessGate


class OwnerComposedCatalogCoordinator:
    def __init__(self, bindings: CatalogOwnerBindings) -> None:
        self.bindings = bindings
        self.readiness_gate = CatalogReadinessGate()
        self.readiness_gate.require_ready(bindings)
        self.service = CatalogManagementService(
            commands=bindings.management.instance,
            repository=bindings.repository.instance,
            publication=bindings.publication.instance)
        self.handlers = CatalogApiHandlers(self.service)

    def readiness(self):
        return self.readiness_gate.evaluate(self.bindings)


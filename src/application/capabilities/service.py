"""Deterministic capability catalog search over immutable snapshots."""

from __future__ import annotations

from src.domain.capabilities import (
    CapabilityCatalogSnapshot, CapabilityEligibility, CapabilityKind, CapabilityManifest,
    CapabilityQuery, CapabilitySearchResult, LossProfile, PluginReadiness, SideEffectClass,
    PreconditionOperator, PreconditionSource, version_satisfies,
)


class CapabilityNotFound(LookupError):
    pass


class CapabilityCatalogService:
    def __init__(self, snapshot: CapabilityCatalogSnapshot) -> None:
        self._snapshot = snapshot

    def snapshot(self, *, owner_scope: str) -> CapabilityCatalogSnapshot:
        if type(owner_scope) is not str or not owner_scope:
            raise ValueError("owner scope is required")
        return self._snapshot

    def get(self, *, owner_scope: str, capability_id: str, version: str,
            snapshot_revision: str | None = None) -> CapabilityManifest | None:
        self._check_snapshot(snapshot_revision)
        for manifest in self._snapshot.manifests:
            if manifest.capability_id == capability_id and manifest.version == version:
                return manifest
        return None

    def search(self, *, owner_scope: str, query: CapabilityQuery,
               snapshot_revision: str | None = None) -> CapabilitySearchResult:
        self._check_snapshot(snapshot_revision)
        available = set(query.available_contracts)
        signals = set(query.observed_signals)
        signal_values: dict[str, tuple[object, ...]] = {}
        for fact in query.signal_facts:
            signal_values[fact.signal_type] = signal_values.get(fact.signal_type, ()) + (fact.value,)
        permissions = set(query.allowed_permissions)
        policy_facts = dict(query.policy_facts)
        resource_facts = dict(query.resource_facts)
        required = set(query.required_effects)
        rows: list[CapabilityEligibility] = []
        for manifest in self._snapshot.manifests:
            reasons: list[str] = []
            preconditions: list[str] = []
            degraded_limitations: tuple[str, ...] = ()
            effective_effects = manifest.effects
            effective_quality = manifest.quality.expected_floor
            for condition in manifest.preconditions:
                facts = ({name: True for name in available} if condition.source is PreconditionSource.CONTRACT
                         else policy_facts if condition.source is PreconditionSource.POLICY
                         else resource_facts)
                actual_values = (signal_values.get(condition.key, ())
                                 if condition.source is PreconditionSource.SIGNAL
                                 else (() if condition.key not in facts else (facts[condition.key],)))
                satisfied = (bool(actual_values) if condition.operator is PreconditionOperator.PRESENT
                             else any(actual == condition.expected for actual in actual_values)
                                  if condition.operator is PreconditionOperator.EQUALS
                             else any(type(actual) in {int, float} and type(actual) is not bool
                                      and actual >= condition.expected for actual in actual_values)
                                  if condition.operator is PreconditionOperator.GTE
                             else any(type(actual) in {int, float} and type(actual) is not bool
                                      and actual <= condition.expected for actual in actual_values))
                evaluation = f"manifest_precondition:{condition.precondition_id}:" + ("satisfied" if satisfied else "unsatisfied")
                preconditions.append(evaluation)
                if not satisfied:
                    reasons.append(evaluation)
            if manifest.readiness is PluginReadiness.READY:
                preconditions.append("readiness:READY")
            elif manifest.readiness is PluginReadiness.DEGRADED and query.allow_degraded:
                effective_effects = manifest.degraded_effects
                effective_quality = manifest.degraded_quality_floor
                degraded_limitations = manifest.readiness_reasons
                preconditions.append("readiness:DEGRADED_EXPLICIT")
            else:
                reasons.append(f"readiness:{manifest.readiness.value}")
            if not version_satisfies(manifest.plugin.plugin_version,
                                     manifest.plugin.plugin_version_range):
                reasons.append("plugin_version_incompatible")
            if manifest.input_contracts and not set(manifest.input_contracts).intersection(available):
                reasons.append("input_contract_unsatisfied")
            else:
                preconditions.append("input_contracts:satisfied")
            missing_signals = set(manifest.required_signals).difference(signals)
            if missing_signals:
                reasons.append("missing_signals:" + ",".join(sorted(missing_signals)))
            else:
                preconditions.append("signals:satisfied")
            missing_permissions = set(manifest.security.required_permissions).difference(permissions)
            if missing_permissions:
                reasons.append("permission_not_available:" + ",".join(sorted(missing_permissions)))
            if manifest.cost.rank > query.max_cost_rank:
                reasons.append("cost_ceiling_exceeded")
            if manifest.cost.latency_ms > query.latency_ceiling_ms:
                reasons.append("latency_ceiling_exceeded")
            if manifest.quality.loss_profile not in query.allowed_loss_profiles:
                reasons.append("loss_profile_not_allowed")
            if manifest.security.side_effect_class not in query.allowed_side_effects:
                reasons.append("side_effect_not_allowed")
            if manifest.security.data_egress not in query.allowed_data_egress:
                reasons.append("data_egress_not_allowed")
            if query.locality == "LOCAL_ONLY" and manifest.plugin.provider != "local":
                reasons.append("locality_unsatisfied")
            risk = ({SideEffectClass.NONE: 0, SideEffectClass.LOCAL_DERIVATION: 1,
                     SideEffectClass.EXTERNAL_READ: 2, SideEffectClass.EXTERNAL_WRITE: 4,
                     SideEffectClass.UNKNOWN: 4}[manifest.security.side_effect_class]
                    + (0 if manifest.security.data_egress == "NONE" else 1))
            risk = min(4, risk)
            if risk > query.risk_ceiling:
                reasons.append("risk_ceiling_exceeded")
            quality = dict(effective_quality)
            for dimension, floor in query.quality_floor:
                if quality.get(dimension, 0.0) < floor:
                    reasons.append(f"quality_floor_unsatisfied:{dimension}")
            covered = required.intersection(effective_effects)
            effect_coverage = 1.0 if not required else len(covered) / len(required)
            if required and not covered:
                reasons.append("no_required_effect")
            if manifest.readiness is PluginReadiness.DEGRADED and required and covered != required:
                reasons.append("degraded_goal_effects_unsatisfied")
            hard_reasons = tuple(item for item in reasons if not item.startswith("degraded:"))
            eligible = not hard_reasons
            explanation = (
                f"effect_coverage:{effect_coverage:.6f}",
                f"loss:{manifest.quality.loss_profile.value}",
                f"cost_rank:{manifest.cost.rank}",
                f"side_effect:{manifest.security.side_effect_class.value}",
                f"egress:{manifest.security.data_egress}",
                f"readiness:{manifest.readiness.value}",
            )
            rows.append(CapabilityEligibility(
                capability_id=manifest.capability_id, version=manifest.version,
                eligible=eligible, effect_coverage=float(effect_coverage),
                exclusion_reasons=hard_reasons,
                rank_explanation=explanation,
                expected_quality=effective_quality,
                loss_profile=manifest.quality.loss_profile,
                cost_rank=manifest.cost.rank,
                side_effect_class=manifest.security.side_effect_class,
                data_egress=manifest.security.data_egress,
                readiness=manifest.readiness,
                precondition_evaluation=tuple(sorted(preconditions)),
                latency_ms=manifest.cost.latency_ms,
                security_risk=risk,
                degraded_limitations=degraded_limitations,
            ))
        loss_rank = {LossProfile.NONE: 0, LossProfile.REVERSIBLE: 1,
                     LossProfile.DECLARED_LOSSY: 2, LossProfile.UNKNOWN: 3}
        effect_rank = {SideEffectClass.NONE: 0, SideEffectClass.LOCAL_DERIVATION: 1,
                       SideEffectClass.EXTERNAL_READ: 2, SideEffectClass.EXTERNAL_WRITE: 3,
                       SideEffectClass.UNKNOWN: 4}
        rows.sort(key=lambda item: (not item.eligible, -item.effect_coverage,
                                   loss_rank[item.loss_profile], effect_rank[item.side_effect_class],
                                   item.cost_rank, item.capability_id, item.version))
        candidates = tuple(item for item in rows if item.eligible)[:query.limit]
        excluded = tuple(item for item in rows if not item.eligible)
        return CapabilitySearchResult(self._snapshot.catalog_revision, candidates, excluded)

    def _check_snapshot(self, revision: str | None) -> None:
        if revision is not None and revision != self._snapshot.catalog_revision:
            raise ValueError("catalog revision mismatch")

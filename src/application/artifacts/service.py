"""Artifact inspect, proposal, authorized execution and quality loop services."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib

from src.application.artifacts.ports import (
    ArtifactContentPort, ArtifactWorkflowUnitOfWorkPort, PolicyAuthorizationPort,
    ResourceLeasePort, LocalDerivationNotApplied, LocalDerivationNoText,
    ExternalReadDerivationNoText,
)
from src.application.capabilities.ports import CapabilityCatalogPort, CapabilityPluginRegistryPort
from src.domain.artifacts import (
    ArtifactExecution, ArtifactExecutionStep, ArtifactProvenanceEdge, ArtifactRef,
    AuthorizationDecision, AuthorizationState, CapabilityTransformationPlanProposal,
    ExecutionProgressCursor, ExecutionProgressEvent, ExecutionReceipt, ExecutionState,
    GoalSpec, InspectionRecord, PartialArtifactResult, PlanBounds, QualityDecision,
    QualityReport, StepState, TransformIntent, TransformIntentState, TransformationStep,
)
from src.domain.capabilities import (
    CapabilityCatalogSnapshot, CapabilityKind, CapabilityQuery, CapabilitySignalFact,
    PluginReadiness, SideEffectClass, canonical_hash,
)


class ArtifactWorkflowError(RuntimeError):
    pass


class ArtifactInspectionService:
    def __init__(self, *, content: ArtifactContentPort,
                 plugins: CapabilityPluginRegistryPort) -> None:
        self._content = content
        self._plugins = plugins

    def inspect(self, *, artifact: ArtifactRef, requested_signals: tuple[str, ...],
                catalog: CapabilityCatalogSnapshot, byte_limit: int,
                deadline: datetime, inspection_id: str, created_at: datetime) -> InspectionRecord:
        if type(byte_limit) is not int or byte_limit <= 0:
            raise ValueError("byte limit must be positive")
        content = self._content.read_immutable(artifact, byte_limit=byte_limit, deadline=deadline)
        signals = []
        warnings: list[str] = []
        for manifest in catalog.manifests:
            if CapabilityKind.INSPECTOR not in manifest.kinds or manifest.readiness is not PluginReadiness.READY:
                continue
            plugin = self._plugins.plugin(capability_id=manifest.capability_id, version=manifest.version)
            if plugin is None:
                warnings.append(f"plugin_unavailable:{manifest.identity}")
                continue
            emitted = plugin.inspect(artifact=artifact, requested_signals=requested_signals,
                                     content=content, deadline=deadline)
            signals.extend(emitted)
        state = "INSPECTED" if signals else "PARTIAL"
        return InspectionRecord(inspection_id=inspection_id, artifact_ref=artifact,
                                catalog_revision=catalog.catalog_revision,
                                signals=tuple(sorted(signals, key=lambda item: item.signal_id)),
                                warnings=tuple(warnings), state=state, created_at=created_at)


class TransformationPlannerService:
    """Pure proposal service: no policy, repository, plugin or executor dependency."""
    def __init__(self, catalog: CapabilityCatalogPort) -> None:
        self._catalog = catalog

    def propose(self, *, artifact: ArtifactRef, goal: GoalSpec, inspection: InspectionRecord,
                catalog: CapabilityCatalogSnapshot, proposal_id: str, deadline: datetime,
                cost_ceiling: int) -> CapabilityTransformationPlanProposal:
        if inspection.artifact_ref != artifact or inspection.catalog_revision != catalog.catalog_revision:
            raise ArtifactWorkflowError("inspection binding mismatch")
        signal_names = tuple(sorted({item.signal_type for item in inspection.signals}))
        signal_facts = tuple(sorted((CapabilitySignalFact(
            signal_type=item.signal_type, value=item.value, confidence=item.confidence,
            evidence_ref=item.evidence_ref, producer=item.producer, warnings=item.warnings)
            for item in inspection.signals), key=lambda item: item.canonical_key))
        declared_contracts = {"artifact.raw.v1"}
        for signal in inspection.signals:
            if signal.signal_type == "contract.available" and type(signal.value) is str:
                declared_contracts.add(signal.value)
        constraints = dict(goal.constraints)
        allowed = constraints.get("allowed_permissions", ())
        if type(allowed) is not tuple:
            allowed = ()
        allowed_loss = constraints.get("allowed_loss_profiles")
        allowed_side_effects = constraints.get("allowed_side_effects")
        allowed_egress = constraints.get("allowed_data_egress", ("NONE",))
        from src.domain.capabilities import LossProfile, SideEffectClass
        def search(required_effects: tuple[str, ...], contracts: set[str]):
            query = CapabilityQuery(
                required_effects=required_effects,
                available_contracts=tuple(sorted(contracts)), observed_signals=signal_names,
                allowed_permissions=tuple(sorted(set(allowed))), quality_floor=goal.quality_floor,
                signal_facts=signal_facts,
                max_cost_rank=cost_ceiling,
                latency_ceiling_ms=int(constraints.get("latency_ceiling_ms", 2**63 - 1)),
                allowed_loss_profiles=(tuple(LossProfile(item) for item in allowed_loss)
                                       if type(allowed_loss) is tuple else tuple(LossProfile)),
                allowed_side_effects=(tuple(SideEffectClass(item) for item in allowed_side_effects)
                                      if type(allowed_side_effects) is tuple else tuple(SideEffectClass)),
                allowed_data_egress=(allowed_egress if type(allowed_egress) is tuple else ("NONE",)),
                locality=str(constraints.get("locality", "ANY")),
                risk_ceiling=int(constraints.get("risk_ceiling", 4)),
                allow_degraded=bool(constraints.get("allow_degraded", False)), limit=200)
            return self._catalog.search(owner_scope=artifact.owner_scope, query=query,
                                        snapshot_revision=catalog.catalog_revision)
        manifest_by_identity = {item.identity: item for item in catalog.manifests}
        selected: list[TransformationStep] = []
        alternatives: list[TransformationStep] = []
        covered: set[str] = set()
        available_contracts = set(declared_contracts)
        eligibility_by_identity = {}
        for _ in range(12):
            remaining = tuple(sorted(set(goal.desired_effects).difference(covered)))
            if not remaining:
                break
            result = search(remaining, available_contracts)
            for row in result.candidates + result.excluded_candidates:
                eligibility_by_identity[(row.capability_id, row.version)] = row
            choice = None
            for row in result.candidates:
                manifest = manifest_by_identity.get(f"{row.capability_id}@{row.version}")
                if (manifest is not None and CapabilityKind.INSPECTOR not in manifest.kinds
                        and CapabilityKind.VERIFIER not in manifest.kinds
                        and (manifest.capability_id, manifest.version) not in {
                            (item.capability_id, item.capability_version) for item in selected}
                        and set(manifest.effects).intersection(remaining)):
                    choice = (row, manifest)
                    break
            if choice is None:
                break
            row, manifest = choice
            contribution = set(manifest.effects).intersection(remaining)
            step = TransformationStep(
                step_id=f"step-{len(selected) + 1}", capability_id=manifest.capability_id,
                capability_version=manifest.version,
                dependency_ids=(() if not selected else (selected[-1].step_id,)),
                input_refs=(artifact,), expected_effects=tuple(sorted(contribution or {"quality_report"})),
                expected_quality_improvement=float(max(row.expected_quality, default=("", 0.0))[1]
                                                   if row.expected_quality else 0.0),
            )
            selected.append(step); covered.update(contribution)
            available_contracts.update(manifest.output_contracts)
        eligibility = tuple(eligibility_by_identity.values())
        if covered == set(goal.desired_effects):
            produced_contracts = available_contracts.union({"artifact.derived.v1"}).union(
                contract for step in selected
                for contract in manifest_by_identity[
                    f"{step.capability_id}@{step.capability_version}"
                ].output_contracts)
            verifier_query = CapabilityQuery(
                required_effects=("quality_report",),
                available_contracts=tuple(sorted(produced_contracts)),
                observed_signals=signal_names,
                allowed_permissions=tuple(sorted(set(allowed))), quality_floor=(),
                signal_facts=signal_facts,
                max_cost_rank=cost_ceiling,
                allow_degraded=bool(constraints.get("allow_degraded", False)), limit=20)
            verifier_result = self._catalog.search(
                owner_scope=artifact.owner_scope, query=verifier_query,
                snapshot_revision=catalog.catalog_revision)
            for row in verifier_result.candidates:
                manifest = manifest_by_identity[f"{row.capability_id}@{row.version}"]
                if row.eligible and CapabilityKind.VERIFIER in manifest.kinds:
                    selected.append(TransformationStep(
                        step_id=f"step-{len(selected) + 1}",
                        capability_id=manifest.capability_id,
                        capability_version=manifest.version,
                        dependency_ids=(() if not selected else (selected[-1].step_id,)),
                        input_refs=(artifact,), expected_effects=("quality_report",),
                        expected_quality_improvement=max(
                            (score for _, score in row.expected_quality), default=0.0)))
                    break
        # Preserve materially distinct eligible candidates as bounded alternatives.
        chosen = {(s.capability_id, s.capability_version) for s in selected}
        for row in eligibility:
            if not row.eligible or (row.capability_id, row.version) in chosen:
                continue
            manifest = manifest_by_identity[f"{row.capability_id}@{row.version}"]
            if CapabilityKind.INSPECTOR in manifest.kinds:
                continue
            alternatives.append(TransformationStep(
                step_id=f"alternative-{len(alternatives) + 1}", capability_id=row.capability_id,
                capability_version=row.version, dependency_ids=(), input_refs=(artifact,),
                expected_effects=tuple(sorted(set(manifest.effects).intersection(goal.desired_effects))),
                expected_quality_improvement=max((score for _, score in row.expected_quality), default=0.0),
            ))
            if len(alternatives) == 2:
                break
        bounds = PlanBounds(max_plan_attempts=3, max_step_executions=12,
                            max_alternative_transitions=2, max_no_improvement_transitions=1,
                            minimum_quality_improvement=0.02, deadline_at=deadline,
                            cost_ceiling=cost_ceiling)
        missing = tuple(sorted(set(goal.desired_effects).difference(covered)))
        permissions = tuple(sorted({permission for step in selected
                                    for permission in manifest_by_identity[
                                        f"{step.capability_id}@{step.capability_version}"
                                    ].security.required_permissions}))
        degraded_limitations = tuple(sorted({
            limitation
            for row in eligibility if row.eligible and row.readiness is PluginReadiness.DEGRADED
            for limitation in row.degraded_limitations
        }))
        limitations = degraded_limitations + (() if not missing else (
            "missing_effects:" + ",".join(missing),))
        return CapabilityTransformationPlanProposal(
            proposal_id=proposal_id, goal=goal, catalog_snapshot=catalog.catalog_revision,
            catalog_hash=catalog.snapshot_hash, steps=tuple(selected), bounds=bounds,
            expected_quality=tuple(sorted({item for row in eligibility if row.eligible
                                           for item in row.expected_quality})),
            alternatives=tuple(alternatives[:bounds.max_alternative_transitions]),
            authorization_requests=permissions,
            known_limitations=limitations,
        )


class ArtifactAuthorizationService:
    def __init__(self, policy: PolicyAuthorizationPort) -> None:
        self._policy = policy

    def authorize(self, *, proposal: CapabilityTransformationPlanProposal,
                  supplied_proposal_hash: str, principal_id: str, owner_scope: str,
                  policy_context_ref: str, now: datetime) -> AuthorizationDecision:
        if supplied_proposal_hash != proposal.proposal_hash:
            raise ArtifactWorkflowError("proposal hash mismatch")
        return self._policy.authorize_artifact_plan(
            proposal=proposal, principal_id=principal_id, owner_scope=owner_scope,
            policy_context_ref=policy_context_ref, now=now)


class ArtifactExecutionService:
    def __init__(self, *, uow: ArtifactWorkflowUnitOfWorkPort,
                 content: ArtifactContentPort, catalog: CapabilityCatalogPort,
                 plugins: CapabilityPluginRegistryPort, resources: ResourceLeasePort) -> None:
        self._uow = uow
        self._content = content
        self._catalog = catalog
        self._plugins = plugins
        self._resources = resources

    def start(self, *, authorization: AuthorizationDecision,
              proposal: CapabilityTransformationPlanProposal,
              resource_ceiling_ref: str, execution_id: str,
              consumer_id: str, now: datetime,
              expected_authorization_revision: int | None = None,
              expected_authorization_hash: str | None = None) -> tuple[ArtifactExecution, ExecutionProgressCursor]:
        if authorization.decision is not AuthorizationState.AUTHORIZED:
            raise ArtifactWorkflowError("plan is not authorized")
        if type(resource_ceiling_ref) is not str or not resource_ceiling_ref:
            raise ArtifactWorkflowError("resource ceiling reference is required")
        if (authorization.proposal_id != proposal.proposal_id
                or authorization.proposal_hash != proposal.proposal_hash
                or authorization.catalog_revision != proposal.catalog_snapshot
                or authorization.catalog_hash != proposal.catalog_hash):
            raise ArtifactWorkflowError("authorization binding mismatch")
        if authorization.expires_at is not None and now >= authorization.expires_at:
            raise ArtifactWorkflowError("authorization expired")
        self._resources.validate_artifact_ceiling(resource_ceiling_ref=resource_ceiling_ref,
            authorization=authorization, proposal=proposal)
        steps = tuple(ArtifactExecutionStep(
            execution_id=execution_id, step_id=step.step_id,
            state=(StepState.READY if index == 0 else StepState.PENDING),
            attempt=0, updated_at=now) for index, step in enumerate(proposal.steps))
        execution = ArtifactExecution(
            execution_id=execution_id, authorization_id=authorization.authorization_id,
            proposal_id=proposal.proposal_id, proposal_hash=proposal.proposal_hash,
            catalog_hash=proposal.catalog_hash, owner_scope=authorization.owner_scope,
            state=ExecutionState.AUTHORIZED, steps=steps, progress_sequence=1,
            result_refs=(), created_at=now, updated_at=now,
            plan_bounds=proposal.bounds, resource_ceiling_ref=resource_ceiling_ref,
            resource_principal_id=authorization.principal)
        event = ExecutionProgressEvent(execution_id=execution_id, sequence=1,
                                       event_type="execution_authorized", state=execution.state.value,
                                       occurred_at=now)
        cursor = ExecutionProgressCursor(execution_id=execution_id, consumer_id=consumer_id,
                                         last_sequence=0, updated_at=now)
        expected_revision = (authorization.authorization_revision
                             if expected_authorization_revision is None
                             else expected_authorization_revision)
        expected_hash = (authorization.authorization_hash
                         if expected_authorization_hash is None
                         else expected_authorization_hash)
        with self._uow as tx:
            saved = tx.compare_and_start_execution(
                authorization_id=authorization.authorization_id,
                owner_scope=authorization.owner_scope,
                expected_revision=expected_revision, expected_hash=expected_hash,
                execution=execution, event=event, cursor=cursor)
            if not saved:
                raise ValueError("stale authorization revision")
            tx.commit()
        return execution, cursor

    def execute_next(self, *, execution_id: str, owner_scope: str,
                     now: datetime) -> ArtifactExecution:
        with self._uow as tx:
            execution = tx.execution(execution_id, owner_scope=owner_scope)
            if execution is None:
                raise ArtifactWorkflowError("execution not found")
            proposal = tx.proposal(execution.proposal_id, owner_scope=owner_scope)
            authorization = tx.authorization(execution.authorization_id, owner_scope=owner_scope)
        if proposal is None or authorization is None:
            raise ArtifactWorkflowError("execution bindings unavailable")
        if proposal.proposal_hash != execution.proposal_hash or authorization.proposal_hash != execution.proposal_hash:
            raise ArtifactWorkflowError("persisted proposal binding mismatch")
        if execution.state in {ExecutionState.SUCCEEDED, ExecutionState.PARTIAL,
                               ExecutionState.FAILED, ExecutionState.CANCELLED}:
            self._resources.close_artifact_execution(execution_id=execution_id, owner_scope=owner_scope)
            return execution
        recovered = self._recover_committed_transform(execution=execution, proposal=proposal, now=now)
        if recovered is not None:
            self._resources.close_artifact_execution(execution_id=execution_id, owner_scope=owner_scope)
            return recovered
        if execution.plan_bounds is None or now >= execution.plan_bounds.deadline_at:
            return self.terminate(execution_id=execution_id, owner_scope=owner_scope,
                                  state=ExecutionState.FAILED, reason="deadline_exhausted", now=now)
        if sum(item.attempt for item in execution.steps) >= execution.plan_bounds.max_step_executions:
            return self.terminate(execution_id=execution_id, owner_scope=owner_scope,
                                  state=ExecutionState.FAILED, reason="step_bound_exhausted", now=now)
        ready = next((item for item in execution.steps if item.state is StepState.READY), None)
        if ready is None:
            return execution
        planned = next(item for item in proposal.steps if item.step_id == ready.step_id)
        if execution.active_alternative_id is not None:
            alternative = next((item for item in proposal.alternatives
                                if item.step_id == execution.active_alternative_id), None)
            if alternative is None:
                raise ArtifactWorkflowError("selected alternative is absent from proposal")
            planned = replace(alternative, step_id=ready.step_id,
                              dependency_ids=planned.dependency_ids)
        manifest = self._catalog.get(owner_scope=owner_scope, capability_id=planned.capability_id,
                                     version=planned.capability_version,
                                     snapshot_revision=proposal.catalog_snapshot)
        plugin = self._plugins.plugin(capability_id=planned.capability_id,
                                      version=planned.capability_version)
        if (manifest is None or plugin is None
                or manifest.readiness not in {PluginReadiness.READY, PluginReadiness.DEGRADED}):
            raise ArtifactWorkflowError("exact eligible plugin unavailable")
        if manifest.readiness is PluginReadiness.DEGRADED:
            if not set(planned.expected_effects).issubset(manifest.degraded_effects):
                raise ArtifactWorkflowError("degraded capability no longer satisfies authorized step")
        projected_cost = execution.cumulative_cost + manifest.cost.rank
        if projected_cost > proposal.bounds.cost_ceiling:
            return self.terminate(execution_id=execution_id, owner_scope=owner_scope,
                                  state=ExecutionState.FAILED, reason="cost_ceiling_exhausted", now=now)
        lease = self._resources.acquire_artifact_step(
            execution_id=execution_id, step=planned, owner_scope=owner_scope,
            capability=manifest, deadline=proposal.bounds.deadline_at)
        try:
            step_deadline = self._resources.revalidate_artifact_step(lease, deadline=proposal.bounds.deadline_at)
            inputs = (execution.result_refs[-1:] if planned.dependency_ids and execution.result_refs
                      else planned.input_refs)
            contents = tuple(self._content.read_immutable(item, byte_limit=manifest.runtime.max_input_bytes,
                                                          deadline=step_deadline)
                             for item in inputs)
            step_deadline = self._resources.revalidate_artifact_step(lease, deadline=step_deadline)
            if CapabilityKind.VERIFIER in manifest.kinds and CapabilityKind.TRANSFORMER not in manifest.kinds:
                report = plugin.verify(artifact=inputs[-1], content=contents[-1], goal=proposal.goal,
                                       deadline=step_deadline)
                self._resources.revalidate_artifact_step(lease, deadline=step_deadline)
                step_state = {QualityDecision.ACCEPT: StepState.SUCCEEDED,
                              QualityDecision.REJECT: StepState.FAILED,
                              QualityDecision.PARTIAL: StepState.PARTIAL,
                              QualityDecision.INCONCLUSIVE: StepState.FAILED}[report.decision]
                partial = None
                if report.decision is QualityDecision.PARTIAL:
                    scores = report.dimensions
                    satisfied = tuple(sorted(set(proposal.goal.desired_effects)
                                             .difference(report.missing_effects)))
                    partial = PartialArtifactResult(
                        satisfied_effects=satisfied, missing_effects=report.missing_effects,
                        quality_scores=scores, limitations=report.limitations,
                        artifact_refs=execution.result_refs)
                with self._uow as tx:
                    report_ref = tx.append_quality(report, execution_id=execution_id)
                    updated = (self._advance(
                        execution, ready.step_id, step_state, now,
                        quality_report_ref=report_ref, cumulative_cost=projected_cost,
                        partial_result=partial, verification_decision=report.decision)
                        if report.decision is QualityDecision.ACCEPT else
                        self._route_non_accepting_quality(
                            execution=execution, proposal=proposal, planned=planned,
                            ready=ready, report_ref=report_ref, decision=report.decision,
                            partial=partial, projected_cost=projected_cost, now=now))
                    self._resources.validate_artifact_commit(tx, execution_id=execution_id, owner_scope=owner_scope)
                    tx.save_execution(updated); tx.append_progress(self._event(updated, ready.step_id, now)); tx.commit()
                return updated
            started = now
            intent_id = f"intent-{execution_id}-{ready.step_id}-{ready.attempt + 1}"
            intent = TransformIntent(
                intent_id=intent_id, execution_id=execution_id, step_id=ready.step_id,
                owner_scope=owner_scope, capability_id=manifest.capability_id,
                capability_version=manifest.version,
                parameters_hash=canonical_hash(dict(planned.parameters)), input_refs=inputs,
                attempt=ready.attempt + 1, state=TransformIntentState.PERSISTED,
                created_at=now, updated_at=now)
            with self._uow as tx:
                prior_intent = tx.transform_intent(intent_id, owner_scope=owner_scope)
                if prior_intent is None:
                    tx.save_transform_intent(intent); tx.commit()
            if prior_intent is not None:
                derived = (prior_intent.output_refs[0] if prior_intent.output_refs else
                           self._content.find_derived_by_intent(
                               owner_scope=owner_scope, intent_id=intent_id))
                if derived is None:
                    raise ArtifactWorkflowError(
                        "existing transform intent remains UNKNOWN; blind retry prohibited")
                try:
                    self._validate_derived(derived, owner_scope=owner_scope, parents=inputs)
                    return self._commit_applied(
                        execution=execution, ready=ready, intent=prior_intent,
                        manifest=manifest, derived=derived, inputs=inputs,
                        started=started, now=now, projected_cost=projected_cost,
                        region_map_ref=None)
                except BaseException as exc:
                    self._record_unknown(
                        intent=prior_intent, manifest=manifest, inputs=inputs,
                        ready=ready, started=started, error_code=type(exc).__name__)
                    raise ArtifactWorkflowError(
                        "derived adoption outcome UNKNOWN; reconciliation required") from exc
            transform_pending = True
            try:
                step_deadline = self._resources.revalidate_artifact_step(lease, deadline=step_deadline)
                effect = plugin.transform(step=planned, inputs=inputs,
                                           contents=contents,
                                           deadline=step_deadline)
                transform_pending = False
                self._resources.revalidate_artifact_step(lease, deadline=step_deadline)
                if len(effect.content) > manifest.runtime.max_output_bytes:
                    raise ArtifactWorkflowError("transform output limit exceeded")
                output_hash = "sha256:" + hashlib.sha256(effect.content).hexdigest()
                derived = self._content.put_derived(
                    owner_scope=owner_scope, parents=inputs, content=effect.content,
                    media_claims=effect.output_contracts,
                    labels=(("capability", manifest.identity), ("transform_intent", intent_id)),
                    expected_hash=output_hash)
                self._validate_derived(derived, owner_scope=owner_scope,
                                       parents=inputs, expected_hash=output_hash)
                return self._commit_applied(
                    execution=execution, ready=ready, intent=intent,
                    manifest=manifest, derived=derived, inputs=inputs,
                    started=started, now=now, projected_cost=projected_cost,
                    region_map_ref=effect.region_map_ref)
            except (LocalDerivationNotApplied, ExternalReadDerivationNoText) as exc:
                local_outcome = (isinstance(exc, LocalDerivationNotApplied)
                        and manifest.security.side_effect_class is SideEffectClass.LOCAL_DERIVATION
                        and manifest.security.data_egress == "NONE")
                completed_external_empty = (isinstance(exc, ExternalReadDerivationNoText)
                        and manifest.security.side_effect_class is SideEffectClass.EXTERNAL_READ
                        and manifest.security.data_egress == "CONTENT")
                if transform_pending and (local_outcome or completed_external_empty):
                    return self._commit_local_not_applied(
                        execution=execution, ready=ready, intent=intent,
                        inputs=inputs, started=started, reason=str(exc),
                        no_text=isinstance(exc, (LocalDerivationNoText, ExternalReadDerivationNoText)))
                self._record_unknown(intent=intent, manifest=manifest, inputs=inputs,
                                     ready=ready, started=started, error_code=type(exc).__name__)
                raise ArtifactWorkflowError("post-intent outcome UNKNOWN; reconciliation required") from exc
            except BaseException as exc:
                self._record_unknown(intent=intent, manifest=manifest, inputs=inputs,
                                     ready=ready, started=started,
                                     error_code=type(exc).__name__)
                raise ArtifactWorkflowError(
                    "post-intent outcome UNKNOWN; authoritative reconciliation required") from exc
        finally:
            self._resources.release_artifact_step(lease)

    def _recover_committed_transform(self, *, execution, proposal, now):
        """Adopt only an original committed effect; this path never dispatches.

        Current execution authority controls future work, not the truth of a
        past Artifact commit. Unknown bytes stay unknown even after expiry.
        """
        ready = next((item for item in execution.steps if item.state is StepState.READY), None)
        if ready is None:
            return None
        intent_id = f'intent-{execution.execution_id}-{ready.step_id}-{ready.attempt + 1}'
        with self._uow as tx:
            intent = tx.transform_intent(intent_id, owner_scope=execution.owner_scope)
        if intent is None:
            return None
        planned = next(item for item in proposal.steps if item.step_id == ready.step_id)
        if execution.active_alternative_id is not None:
            alternative = next((item for item in proposal.alternatives
                if item.step_id == execution.active_alternative_id), None)
            if alternative is None:
                raise ArtifactWorkflowError('persisted alternative is missing')
            planned = replace(alternative, step_id=ready.step_id, dependency_ids=planned.dependency_ids)
        inputs = execution.result_refs[-1:] if planned.dependency_ids and execution.result_refs else planned.input_refs
        if (intent.execution_id != execution.execution_id or intent.step_id != ready.step_id
                or intent.capability_id != planned.capability_id or intent.capability_version != planned.capability_version
                or intent.parameters_hash != canonical_hash(dict(planned.parameters)) or intent.input_refs != inputs):
            raise ArtifactWorkflowError('persisted transform intent differs from the original plan')
        derived = self._content.find_derived_by_intent(owner_scope=execution.owner_scope, intent_id=intent_id)
        if derived is None:
            raise ArtifactWorkflowError('existing transform intent remains UNKNOWN; blind retry prohibited')
        self._validate_derived(derived, owner_scope=execution.owner_scope, parents=inputs)
        manifest = self._catalog.get(owner_scope=execution.owner_scope, capability_id=intent.capability_id,
            version=intent.capability_version, snapshot_revision=proposal.catalog_snapshot)
        if manifest is None:
            raise ArtifactWorkflowError('original capability receipt interpretation is unavailable')
        return self._commit_applied(execution=execution, ready=ready, intent=intent,
            manifest=manifest, derived=derived, inputs=inputs, started=intent.created_at, now=now,
            projected_cost=execution.cumulative_cost + manifest.cost.rank, region_map_ref=None)

    @staticmethod
    def _validate_derived(derived: ArtifactRef, *, owner_scope: str,
                          parents: tuple[ArtifactRef, ...],
                          expected_hash: str | None = None) -> None:
        if (type(derived) is not ArtifactRef or derived.owner_scope != owner_scope
                or derived.parent_refs != parents
                or expected_hash is not None and derived.content_hash != expected_hash):
            raise ArtifactWorkflowError("derived artifact binding is invalid")

    def _commit_local_not_applied(self, *, execution, ready, intent, inputs, started, reason, no_text=False):
        finished = datetime.now(timezone.utc)
        reason = "NO_EXTRACTABLE_TEXT" if no_text else "local_derivation_not_applied:" + reason[:350]
        receipt = ExecutionReceipt(
            receipt_id=f"receipt-{intent.execution_id}-{ready.step_id}-{intent.attempt}",
            execution_id=intent.execution_id, step_id=ready.step_id,
            capability_id=intent.capability_id, capability_version=intent.capability_version,
            parameters_hash=intent.parameters_hash,
            input_hashes=tuple(item.content_hash for item in inputs), output_refs=(),
            outcome="PARTIAL" if no_text else "FAILED", started_at=started, finished_at=finished)
        with self._uow as tx:
            current = tx.execution(execution.execution_id, owner_scope=execution.owner_scope)
            if current != execution:
                raise ArtifactWorkflowError("execution changed before local failure commit")
            updated = replace(current, state=ExecutionState.PARTIAL if no_text else ExecutionState.FAILED, terminal_reason=reason,
                              progress_sequence=current.progress_sequence + 1, updated_at=finished)
            tx.save_transform_intent(replace(intent, error_code=reason, updated_at=finished))
            tx.append_receipt(receipt)
            tx.save_execution(updated)
            tx.append_progress(self._event(updated, ready.step_id, finished))
            tx.commit()
        self._resources.close_artifact_execution(
            execution_id=execution.execution_id, owner_scope=execution.owner_scope)
        return updated

    def _record_unknown(self, *, intent: TransformIntent, manifest: object,
                        inputs: tuple[ArtifactRef, ...], ready: ArtifactExecutionStep,
                        started: datetime, error_code: str) -> None:
        finished = datetime.now(timezone.utc)
        unknown = replace(intent, state=TransformIntentState.UNKNOWN,
                          updated_at=finished, error_code=error_code)
        receipt = ExecutionReceipt(
            receipt_id=f"receipt-{intent.execution_id}-{ready.step_id}-{intent.attempt}",
            execution_id=intent.execution_id, step_id=ready.step_id,
            capability_id=intent.capability_id, capability_version=intent.capability_version,
            parameters_hash=intent.parameters_hash,
            input_hashes=tuple(item.content_hash for item in inputs), output_refs=(),
            outcome="UNKNOWN", started_at=started, finished_at=finished)
        with self._uow as tx:
            tx.save_transform_intent(unknown); tx.append_receipt(receipt); tx.commit()

    def _commit_applied(self, *, execution: ArtifactExecution,
                        ready: ArtifactExecutionStep, intent: TransformIntent,
                        manifest: object, derived: ArtifactRef,
                        inputs: tuple[ArtifactRef, ...], started: datetime,
                        now: datetime, projected_cost: int,
                        region_map_ref: str | None) -> ArtifactExecution:
        receipt = ExecutionReceipt(
            receipt_id=f"receipt-{execution.execution_id}-{ready.step_id}-{intent.attempt}",
            execution_id=execution.execution_id, step_id=ready.step_id,
            capability_id=intent.capability_id, capability_version=intent.capability_version,
            parameters_hash=intent.parameters_hash,
            input_hashes=tuple(item.content_hash for item in inputs), output_refs=(derived,),
            outcome="APPLIED", started_at=started, finished_at=now)
        edge = ArtifactProvenanceEdge(
            edge_id=f"edge-{execution.execution_id}-{ready.step_id}-{intent.attempt}",
            inputs=inputs, output=derived,
            capability=f"{intent.capability_id}@{intent.capability_version}",
            parameters_hash=receipt.parameters_hash, receipt_ref=receipt.receipt_id,
            loss_declaration=manifest.quality.loss_profile.value,
            region_map_ref=region_map_ref)
        updated = self._advance(execution, ready.step_id, StepState.SUCCEEDED, now,
                                receipt_ref=receipt.receipt_id, result_ref=derived,
                                provenance_ref=edge.edge_id,
                                cumulative_cost=projected_cost)
        applied_intent = replace(intent, state=TransformIntentState.APPLIED,
                                 updated_at=now, output_refs=(derived,), error_code=None)
        with self._uow as tx:
            tx.save_transform_intent(applied_intent)
            tx.append_receipt(receipt); tx.append_provenance(edge)
            tx.save_execution(updated)
            tx.append_progress(self._event(updated, ready.step_id, now)); tx.commit()
        return updated

    def record_no_improvement(self, *, execution_id: str, owner_scope: str,
                              now: datetime) -> ArtifactExecution:
        with self._uow as tx:
            execution = tx.execution(execution_id, owner_scope=owner_scope)
            if execution is None:
                raise ArtifactWorkflowError("execution not found")
            proposal = tx.proposal(execution.proposal_id, owner_scope=owner_scope)
            if proposal is None or execution.plan_bounds is None:
                raise ArtifactWorkflowError("proposal bounds unavailable")
            next_no_improvement = execution.no_improvement_count + 1
            if next_no_improvement > execution.plan_bounds.max_no_improvement_transitions:
                updated = replace(
                    execution, state=ExecutionState.FAILED,
                    no_improvement_count=execution.plan_bounds.max_no_improvement_transitions,
                    progress_sequence=execution.progress_sequence + 1,
                    terminal_reason="no_improvement_bound_exhausted", updated_at=now)
            else:
                candidate = (proposal.alternatives[execution.alternative_count]
                             if execution.alternative_count < len(proposal.alternatives)
                             and execution.alternative_count
                                < execution.plan_bounds.max_alternative_transitions else None)
                ready = next((item for item in execution.steps if item.state is StepState.READY), None)
                primary = (None if ready is None else
                           next((item for item in proposal.steps if item.step_id == ready.step_id), None))
                materially_distinct = (candidate is not None and primary is not None
                                       and (candidate.capability_id, candidate.capability_version,
                                            candidate.parameters)
                                       != (primary.capability_id, primary.capability_version,
                                           primary.parameters)
                                       and candidate.expected_quality_improvement
                                       >= execution.plan_bounds.minimum_quality_improvement)
                updated = replace(
                    execution, no_improvement_count=next_no_improvement,
                    alternative_count=(execution.alternative_count + 1
                                       if materially_distinct else execution.alternative_count),
                    active_alternative_id=(candidate.step_id if materially_distinct else None),
                    progress_sequence=execution.progress_sequence + 1, updated_at=now,
                    terminal_reason=(None if materially_distinct else "no_material_improvement"))
            tx.save_execution(updated)
            tx.append_progress(self._event(updated, "alternative-transition", now))
            tx.commit()
        return updated

    @staticmethod
    def _route_non_accepting_quality(*, execution: ArtifactExecution,
                                     proposal: CapabilityTransformationPlanProposal,
                                     planned: TransformationStep,
                                     ready: ArtifactExecutionStep, report_ref: str,
                                     decision: QualityDecision,
                                     partial: PartialArtifactResult | None,
                                     projected_cost: int, now: datetime) -> ArtifactExecution:
        bounds = execution.plan_bounds
        if bounds is None:
            raise ArtifactWorkflowError("quality transition requires plan bounds")
        next_no_improvement = execution.no_improvement_count + 1
        candidate = (proposal.alternatives[execution.alternative_count]
                     if next_no_improvement <= bounds.max_no_improvement_transitions
                     and execution.alternative_count < len(proposal.alternatives)
                     and execution.alternative_count < bounds.max_alternative_transitions else None)
        materially_distinct = (candidate is not None
                               and (candidate.capability_id, candidate.capability_version,
                                    candidate.parameters)
                               != (planned.capability_id, planned.capability_version,
                                   planned.parameters)
                               and candidate.expected_quality_improvement
                               >= bounds.minimum_quality_improvement)
        if not materially_distinct:
            terminal_step = (StepState.PARTIAL if decision is QualityDecision.PARTIAL
                             else StepState.FAILED)
            return ArtifactExecutionService._advance(
                execution, ready.step_id, terminal_step, now,
                quality_report_ref=report_ref, cumulative_cost=projected_cost,
                partial_result=partial, verification_decision=decision)
        items = list(execution.steps)
        index = next(index for index, item in enumerate(items) if item.step_id == ready.step_id)
        items[index] = replace(
            items[index], state=StepState.READY, attempt=items[index].attempt + 1,
            updated_at=now, quality_report_ref=report_ref,
            verification_decision=decision)
        return replace(
            execution, state=ExecutionState.EXECUTING, steps=tuple(items),
            progress_sequence=execution.progress_sequence + 1,
            cumulative_cost=projected_cost,
            alternative_count=execution.alternative_count + 1,
            no_improvement_count=next_no_improvement,
            active_alternative_id=candidate.step_id,
            partial_result=partial, terminal_reason=None, updated_at=now)

    @staticmethod
    def _advance(execution: ArtifactExecution, step_id: str, state: StepState,
                 now: datetime, *, receipt_ref: str | None = None,
                 quality_report_ref: str | None = None,
                 result_ref: ArtifactRef | None = None,
                 provenance_ref: str | None = None,
                 cumulative_cost: int | None = None,
                 partial_result: PartialArtifactResult | None = None,
                 verification_decision: QualityDecision | None = None) -> ArtifactExecution:
        items = list(execution.steps)
        index = next(index for index, item in enumerate(items) if item.step_id == step_id)
        prior_step = items[index]
        effective_quality_ref = (quality_report_ref if verification_decision is not None
                                 else prior_step.quality_report_ref)
        effective_verification = (verification_decision if verification_decision is not None
                                  else prior_step.verification_decision)
        effective_partial = (partial_result if verification_decision is not None
                             else execution.partial_result)
        items[index] = replace(items[index], state=state, attempt=items[index].attempt + 1,
                               updated_at=now, receipt_ref=receipt_ref,
                               quality_report_ref=effective_quality_ref,
                               provenance_ref=provenance_ref,
                               verification_decision=effective_verification)
        if execution.active_alternative_id is not None:
            items[index] = replace(items[index], state=StepState.READY, updated_at=now)
            aggregate_state = ExecutionState.EXECUTING
        elif index + 1 < len(items):
            items[index + 1] = replace(items[index + 1], state=StepState.READY, updated_at=now)
            aggregate_state = ExecutionState.EXECUTING
        else:
            aggregate_state = {StepState.SUCCEEDED: ExecutionState.SUCCEEDED,
                               StepState.PARTIAL: ExecutionState.PARTIAL}.get(
                                   state, ExecutionState.FAILED)
        results = execution.result_refs + (() if result_ref is None else (result_ref,))
        return replace(execution, state=aggregate_state, steps=tuple(items),
                       progress_sequence=execution.progress_sequence + 1,
                       result_refs=results, updated_at=now,
                       cumulative_cost=(execution.cumulative_cost if cumulative_cost is None else cumulative_cost),
                       partial_result=effective_partial,
                       active_alternative_id=None,
                       terminal_reason=(None if verification_decision in {None, QualityDecision.ACCEPT,
                                                                          QualityDecision.PARTIAL}
                                        else "verification_" + verification_decision.value.lower()))

    def terminate(self, *, execution_id: str, owner_scope: str,
                  state: ExecutionState, reason: str, now: datetime,
                  require_undispatched: bool = False) -> ArtifactExecution:
        if state not in {ExecutionState.FAILED, ExecutionState.CANCELLED,
                         }:
            raise ArtifactWorkflowError("invalid terminal state")
        with self._uow as tx:
            current = tx.execution(execution_id, owner_scope=owner_scope)
            if current is None:
                raise ArtifactWorkflowError("execution not found")
            if require_undispatched and (current.result_refs or
                    tx.has_transform_intents(execution_id, owner_scope=owner_scope)):
                raise ArtifactWorkflowError("execution already has a durable transform intent or result")
            updated = replace(current, state=state, terminal_reason=reason,
                              progress_sequence=current.progress_sequence + 1,
                              updated_at=now)
            tx.save_execution(updated)
            tx.append_progress(self._event(updated, "aggregate", now))
            tx.commit()
        self._resources.close_artifact_execution(execution_id=execution_id, owner_scope=owner_scope)
        return updated

    @staticmethod
    def _event(execution: ArtifactExecution, step_id: str,
               now: datetime) -> ExecutionProgressEvent:
        return ExecutionProgressEvent(execution_id=execution.execution_id,
                                      sequence=execution.progress_sequence,
                                      event_type="step_committed", step_id=step_id,
                                      state=execution.state.value, occurred_at=now)

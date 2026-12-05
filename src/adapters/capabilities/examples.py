"""Inert generic capability examples. They perform no provider or active-content action."""

from __future__ import annotations

from datetime import datetime
from io import BytesIO
from pathlib import PurePosixPath
import re
import zipfile

from src.domain.artifacts import (
    ArtifactRef, ArtifactSignal, GoalSpec, QualityDecision, QualityReport, TransformationStep,
    TransformEffectResult,
)
from src.domain.capabilities import (
    CapabilityCost, CapabilityKind, CapabilityManifest, CapabilityParameter,
    CapabilityPrecondition, CapabilityQuality,
    CapabilityRuntime, CapabilitySecurity, LossProfile, PluginIdentity,
    ParameterValueType, PluginReadiness, PreconditionOperator, PreconditionSource, SideEffectClass,
)


def _manifest(*, capability_id: str, kinds: tuple[CapabilityKind, ...],
              inputs: tuple[str, ...], outputs: tuple[str, ...],
              signals: tuple[str, ...], effects: tuple[str, ...],
              permissions: tuple[str, ...] = ("artifact.derive", "artifact.read"),
              readiness: PluginReadiness = PluginReadiness.READY) -> CapabilityManifest:
    return CapabilityManifest(
        capability_id=capability_id, version="1.0.0",
        plugin=PluginIdentity(plugin_id="example.local-artifact", plugin_version="1.0.0",
                              plugin_version_range="^1.0.0", provider="local",
                              provider_version="1.0.0", adapter_factory="synthetic-capability"),
        kinds=kinds, input_contracts=tuple(sorted(inputs)), output_contracts=tuple(sorted(outputs)),
        required_signals=tuple(sorted(signals)), effects=tuple(sorted(effects)),
        preconditions=(CapabilityPrecondition(
            "declared-signal-or-contract",
            (PreconditionSource.SIGNAL if signals else PreconditionSource.CONTRACT),
            ("content.text_coverage" if "content.text_coverage" in signals
             else tuple(sorted(signals))[0] if signals else tuple(sorted(inputs))[0]),
            (PreconditionOperator.GTE if "content.text_coverage" in signals
             else PreconditionOperator.PRESENT),
            (0.1 if "content.text_coverage" in signals else None)),),
        parameters_schema=(CapabilityParameter(
            "confidence-threshold", ParameterValueType.NUMBER, False, 0.8, 0.0, 1.0),),
        quality=CapabilityQuality(dimensions=("coverage",), confidence_model="declared-example",
                                  loss_profile=LossProfile.DECLARED_LOSSY,
                                  expected_ranges=(("coverage", (0.8, 1.0)),),
                                  expected_floor=(("coverage", 0.8),)),
        cost=CapabilityCost(cpu_units=1, memory_mb=16, io_bytes=4096, latency_ms=10),
        runtime=CapabilityRuntime(determinism="DETERMINISTIC", idempotency="IDEMPOTENT",
                                  max_input_bytes=4 * 1024 * 1024, deadline_ms=1000,
                                  max_concurrency=1, max_output_bytes=4 * 1024 * 1024,
                                  max_memory_mb=64, max_regions=4096,
                                  accelerator_requirements=()),
        security=CapabilitySecurity(side_effect_class=SideEffectClass.LOCAL_DERIVATION,
                                    data_egress="NONE", active_content_handling="PRESERVE_INERT",
                                    required_permissions=tuple(sorted(permissions)),
                                    sandbox_profile="local-untrusted-content"),
        provenance_requirements=("input_hash", "parameters_hash", "receipt"),
        readiness=readiness)


class GenericSignalInspector:
    manifest = _manifest(
        capability_id="example.generic-signal-inspector", kinds=(CapabilityKind.INSPECTOR,),
        inputs=("artifact.raw.v1",), outputs=("artifact.signals.v1",), signals=(),
        effects=("artifact_signals",), permissions=("artifact.read",))

    def inspect(self, *, artifact: ArtifactRef, requested_signals: tuple[str, ...],
                content: bytes, deadline: datetime) -> tuple[ArtifactSignal, ...]:
        requested = set(requested_signals)
        candidates: list[tuple[str, object, float, tuple[str, ...]]] = [
            ("bytes.entropy", float(len(set(content))) / 256.0, 1.0, ()),
            ("content.text_coverage", float(sum(1 for byte in content if 32 <= byte < 127)) /
             max(1.0, float(len(content))), 0.8, ()),
            ("contract.available", "artifact.raw.v1", 1.0, ()),
        ]
        signals = []
        for index, (kind, value, confidence, warnings) in enumerate(candidates, start=1):
            if requested and kind not in requested and "*" not in requested:
                continue
            signals.append(ArtifactSignal(
                signal_id=f"{artifact.artifact_id}-signal-{index}", signal_type=kind,
                value=value, confidence=float(confidence), evidence_ref=f"bytes:0-{len(content)}",
                producer=self.manifest.identity, warnings=warnings, observed_at=None))
        return tuple(signals)

    def transform(self, **_: object) -> TransformEffectResult:
        raise TypeError("inspector does not transform")

    def verify(self, **_: object) -> QualityReport:
        raise TypeError("inspector does not verify")


class SafeArchiveSignalInspector:
    """Reads only a bounded central directory; it never extracts or executes entries."""
    manifest = _manifest(
        capability_id="example.safe-archive-signal-inspector",
        kinds=(CapabilityKind.INSPECTOR,), inputs=("artifact.raw.v1",),
        outputs=("artifact.archive_signals.v1",), signals=(),
        effects=("artifact_signals",), permissions=("artifact.read",))

    def inspect(self, *, artifact: ArtifactRef, requested_signals: tuple[str, ...],
                content: bytes, deadline: datetime) -> tuple[ArtifactSignal, ...]:
        if not content.startswith(b"PK"):
            return ()
        try:
            with zipfile.ZipFile(BytesIO(content), "r") as archive:
                entries = archive.infolist()[:4096]
        except (OSError, zipfile.BadZipFile):
            return ()
        total_compressed = sum(max(1, item.compress_size) for item in entries)
        total_expanded = sum(item.file_size for item in entries)
        ratio = float(total_expanded) / float(max(1, total_compressed))
        encrypted = any(bool(item.flag_bits & 0x1) for item in entries)
        traversal = any(
            PurePosixPath(item.filename.replace("\\", "/")).is_absolute()
            or ".." in PurePosixPath(item.filename.replace("\\", "/")).parts
            for item in entries)
        nesting = max((item.filename.replace("\\", "/").count("/") for item in entries), default=0)
        bomb = ratio > 100.0 or total_expanded > self.manifest.runtime.max_output_bytes
        values = (
            ("container.entries", len(entries)),
            ("container.nesting_depth", nesting),
            ("container.expansion_ratio", ratio),
            ("container.encryption", encrypted),
            ("container.bomb_risk", bomb),
            ("container.path_traversal", traversal),
        )
        requested = set(requested_signals)
        return tuple(ArtifactSignal(
            signal_id=f"{artifact.artifact_id}-archive-{index}", signal_type=name,
            value=value, confidence=1.0, evidence_ref="archive:central-directory",
            producer=self.manifest.identity,
            warnings=(("unsafe_archive_signal",) if name in {
                "container.encryption", "container.bomb_risk", "container.path_traversal"
            } and value else ()))
            for index, (name, value) in enumerate(values, start=1)
            if not requested or "*" in requested or name in requested)

    def transform(self, **_: object) -> TransformEffectResult:
        raise TypeError("inspector does not transform")

    def verify(self, **_: object) -> QualityReport:
        raise TypeError("inspector does not verify")


class VisualRegionSignalInspector:
    """Synthetic signal producer selected by observed bytes, never by MIME or extension."""
    manifest = _manifest(
        capability_id="example.visual-region-signal-inspector",
        kinds=(CapabilityKind.INSPECTOR,), inputs=("artifact.raw.v1",),
        outputs=("artifact.visual_region_signals.v1",), signals=(),
        effects=("artifact_signals",), permissions=("artifact.read",))

    def inspect(self, *, artifact: ArtifactRef, requested_signals: tuple[str, ...],
                content: bytes, deadline: datetime) -> tuple[ArtifactSignal, ...]:
        if b"[visual-region]" not in content:
            return ()
        values = (
            ("content.visual_regions", ("region:0",)),
            ("content.text_coverage", 0.2),
            ("contract.available", "artifact.visual_regions.v1"),
            ("contract.available", "artifact.partial_text.v1"),
        )
        return tuple(ArtifactSignal(
            signal_id=f"{artifact.artifact_id}-visual-{index}", signal_type=name,
            value=value, confidence=0.95, evidence_ref="region:0",
            producer=self.manifest.identity, warnings=())
            for index, (name, value) in enumerate(values, start=1))

    def transform(self, **_: object) -> TransformEffectResult:
        raise TypeError("inspector does not transform")

    def verify(self, **_: object) -> QualityReport:
        raise TypeError("inspector does not verify")


class InertTransformCapability:
    def __init__(self, manifest: CapabilityManifest) -> None:
        self.manifest = manifest

    def inspect(self, **_: object) -> tuple[ArtifactSignal, ...]:
        raise TypeError("transformer does not inspect")

    def transform(self, *, step: TransformationStep, inputs: tuple[ArtifactRef, ...],
                  contents: tuple[bytes, ...], deadline: datetime) -> TransformEffectResult:
        if step.capability_id != self.manifest.capability_id or step.capability_version != self.manifest.version:
            raise ValueError("step capability binding mismatch")
        if not contents:
            raise ValueError("content is required")
        # Bounded inert derivation for compile/domain checks; no active content is executed.
        prefix = (self.manifest.capability_id + "\n").encode("utf-8")
        region_map = ("region-map:source-coordinates"
                      if "source_coordinates" in self.manifest.effects else None)
        return TransformEffectResult(
            content=prefix + contents[0][: self.manifest.runtime.max_input_bytes],
            output_contracts=self.manifest.output_contracts,
            region_map_ref=region_map)

    def verify(self, **_: object) -> QualityReport:
        raise TypeError("transformer does not verify")


class InertQualityVerifier:
    manifest = _manifest(
        capability_id="example.coverage-verifier", kinds=(CapabilityKind.VERIFIER,),
        inputs=("artifact.derived.v1", "artifact.raw.v1"), outputs=("quality.report.v1",),
        signals=(), effects=("quality_report",), permissions=("artifact.read",))

    def inspect(self, **_: object) -> tuple[ArtifactSignal, ...]:
        raise TypeError("verifier does not inspect")

    def transform(self, **_: object) -> TransformEffectResult:
        raise TypeError("verifier does not transform")

    def verify(self, *, artifact: ArtifactRef, content: bytes, goal: GoalSpec,
               deadline: datetime) -> QualityReport:
        coverage = min(1.0, float(len(content)) / max(1.0, float(artifact.size_bytes or len(content) or 1)))
        floor = dict(goal.quality_floor).get("coverage", 0.0)
        decision = QualityDecision.ACCEPT if coverage >= floor else QualityDecision.PARTIAL
        return QualityReport(artifact_ref=artifact, verifier=self.manifest.identity,
                             dimensions=(("coverage", coverage),), decision=decision,
                             evidence_refs=(f"bytes:0-{len(content)}",),
                             missing_effects=(() if decision is QualityDecision.ACCEPT else goal.desired_effects),
                             limitations=(() if decision is QualityDecision.ACCEPT else ("coverage_below_floor",)))


def example_plugins() -> tuple[object, ...]:
    """Every domain is a manifest extension; no planner branch names a format."""
    transform_specs = (
        ("example.visual-region-text-recognizer", ("artifact.visual_regions.v1",),
         ("artifact.text_spans_with_coordinates.v1",),
         ("content.visual_regions",), ("source_coordinates", "text_spans")),
        ("example.text-span-merger", ("artifact.partial_text.v1", "artifact.text_spans_with_coordinates.v1"),
         ("artifact.searchable_text_with_coordinates.v1",),
         ("content.text_coverage",), ("searchable_text", "source_coordinates", "text_spans")),
        ("example.image-understander", ("artifact.visual_regions.v1",),
         ("artifact.image_facts.v1",), ("content.visual_regions",), ("objects", "safe_preview")),
        ("example.audio-transcriber", ("artifact.audio_stream.v1",),
         ("artifact.transcript.v1",), ("content.audio_streams", "content.speech_likelihood"),
         ("speaker_timeline", "transcript_segments")),
        ("example.video-timeline", ("artifact.video_stream.v1",),
         ("artifact.scene_timeline.v1",), ("content.frame_timeline", "content.video_streams"),
         ("keyframes", "scene_timeline")),
        ("example.table-extractor", ("artifact.table_regions.v1",),
         ("artifact.typed_table.v1",), ("content.tabular_structure",),
         ("formula_graph", "table_facts", "typed_cells")),
        ("example.safe-archive-enumerator", ("artifact.container.v1",),
         ("artifact.safe_entry_inventory.v1",),
        ("container.bomb_risk", "container.encryption", "container.entries",
         "container.expansion_ratio", "container.nesting_depth", "container.path_traversal"),
         ("archive_risk_report", "safe_entry_inventory")),
        ("example.code-parser", ("artifact.source_code.v1",),
         ("artifact.symbol_graph.v1",), ("content.source_language",),
         ("dependency_graph", "symbol_graph", "syntax_tree")),
        ("example.database-introspector", ("artifact.database_snapshot.v1",),
         ("artifact.schema_graph.v1",), ("content.database_schema",),
         ("schema_graph", "table_statistics")),
    )
    plugins: list[object] = [GenericSignalInspector(), SafeArchiveSignalInspector(),
                             VisualRegionSignalInspector(), InertQualityVerifier()]
    for capability_id, inputs, outputs, signals, effects in transform_specs:
        permissions = ("artifact.read", "database.introspect.read_only") \
            if capability_id.endswith("database-introspector") else ("artifact.derive", "artifact.read")
        plugins.append(InertTransformCapability(_manifest(
            capability_id=capability_id, kinds=(CapabilityKind.TRANSFORMER,),
            inputs=inputs, outputs=outputs, signals=signals, effects=effects,
            permissions=permissions)))
    return tuple(plugins)

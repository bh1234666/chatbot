"""Document providers adapted to the existing governed Artifact capability ports."""
from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess

from src.application.artifacts.ports import LocalDerivationNotApplied, LocalDerivationNoText

from backend.document_extraction import DocumentExtractionAdapter
from src.domain.artifacts import ArtifactSignal, QualityDecision, QualityReport, TransformEffectResult
from src.domain.capabilities import (
    CapabilityCost, CapabilityKind, CapabilityManifest, CapabilityPrecondition,
    CapabilityParameter, CapabilityQuality, CapabilityRuntime, CapabilitySecurity, LossProfile,
    ParameterValueType, PluginIdentity, PluginReadiness, PreconditionOperator, PreconditionSource,
    SideEffectClass,
)


class LocalDocumentProviderUnavailable(RuntimeError):
    pass


# Part of dream's inspection cache identity: older negative inspections must
# not conceal newly supported source signatures.
DOCUMENT_INSPECTION_REVISION = 'document-model-ocr-v4'


def model_ocr_ready(model_ocr):
    from backend.specialist_only_profile import forbidden_tool
    return (not forbidden_tool('media.ocr') and model_ocr is not None
        and bool(model_ocr.configured))


def _manifest(name, kind, inputs, outputs, effects, *, permissions=("artifact.derive", "artifact.read")):
    return CapabilityManifest(
        capability_id=name, version="1.0.1",
        plugin=PluginIdentity(plugin_id="local.document-content", plugin_version="1.0.0",
            provider="local", adapter_factory="document-content", plugin_version_range="^1.0.0",
            provider_version="1.0.0"),
        kinds=(kind,), input_contracts=tuple(sorted(inputs)), output_contracts=tuple(sorted(outputs)),
        required_signals=(), effects=tuple(sorted(effects)),
        preconditions=(CapabilityPrecondition(precondition_id="input-contract", source=PreconditionSource.CONTRACT,
            key=inputs[0], operator=PreconditionOperator.PRESENT),),
        parameters_schema=(CapabilityParameter(name="encoding", value_type=ParameterValueType.STRING,
            required=False, default="utf-8"),),
        quality=CapabilityQuality(dimensions=("text_validity",), confidence_model="observed-parser-or-ocr-output",
            loss_profile=LossProfile.DECLARED_LOSSY, expected_ranges=(("text_validity", (0.0, 1.0)),),
            expected_floor=(("text_validity", 0.0),)),
        cost=CapabilityCost(cpu_units=1, memory_mb=256, io_bytes=4*1024*1024, latency_ms=1000),
        runtime=CapabilityRuntime(determinism="DETERMINISTIC", idempotency="IDEMPOTENT",
            max_input_bytes=64*1024*1024, deadline_ms=120000, max_concurrency=1,
            max_output_bytes=4*1024*1024, max_memory_mb=512, max_regions=512,
            accelerator_requirements=()),
        security=CapabilitySecurity(side_effect_class=SideEffectClass.LOCAL_DERIVATION,
            data_egress="NONE", active_content_handling="PRESERVE_INERT",
            required_permissions=tuple(sorted(permissions)), sandbox_profile="local-untrusted-content"),
        provenance_requirements=("input_hash", "parameters_hash", "receipt"), readiness=PluginReadiness.READY)


def local_ocr_endpoint(database_path, owner_scope):
    raise LocalDocumentProviderUnavailable('No bundled local OCR engine')


class DocumentContentInspector:
    manifest=_manifest('local.document-content-inspector',CapabilityKind.INSPECTOR,
        ('artifact.raw.v1',),('artifact.document-signals.v1',),('artifact_signals',),permissions=('artifact.read',))

    def __init__(self,database_path,owner_scope,model_ocr=None):
        self.database_path,self.owner_scope=database_path,owner_scope
        self.model_ocr=model_ocr
        self.documents=DocumentExtractionAdapter()

    def inspect(self,*,artifact,requested_signals,content,deadline):
        if artifact.owner_scope!=self.owner_scope or datetime.now(timezone.utc)>=deadline:
            raise LocalDocumentProviderUnavailable('document inspection authority or deadline changed')
        values=[]
        office_type = self.documents.detect_office_type(content)
        if office_type:
            parsed = self.documents.extract(content, office_type)
            ready = parsed.status == 'ok' and bool(parsed.text.strip())
            values.extend([('contract.available', 'artifact.office.text.v1'),
                ('document.office_parser_ready', ready), ('document.ocr_required', False)])
        elif content.startswith(b'%PDF-'):
            parsed=self.documents.extract(content,'application/pdf')
            ready=parsed.status=='ok' and bool(parsed.text.strip()) and not parsed.quality['ocr_recommended']
            values.extend([('contract.available','artifact.pdf.text.v1' if ready else 'artifact.pdf.ocr.v1'),
                ('document.parser_ready',parsed.readiness['ready']),('document.ocr_required',not ready),
                ('document.render_ready',parsed.readiness['backends']['pymupdf']['available']),
                ('document.page_coverage',float(parsed.quality['page_coverage']))])
        elif (any(content.startswith(prefix) for prefix in
                  (b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff', b'GIF87a', b'GIF89a', b'BM', b'II*\x00', b'MM\x00*'))
              or (content.startswith(b'RIFF') and content[8:12] == b'WEBP')):
            values.extend([('contract.available','artifact.image.ocr.v1'),('document.ocr_required',True)])
        else:
            return ()
        from backend.specialist_only_profile import forbidden_tool
        if forbidden_tool('media.ocr'):
            values = [(key, value) for key, value in values
                      if 'ocr' not in key and not (isinstance(value, str) and '.ocr.' in value)]
        if any(key=='document.ocr_required' and value is True for key,value in values):
            values.append(('document.model_ocr_ready',model_ocr_ready(self.model_ocr)))
            try:
                endpoint,_=local_ocr_endpoint(self.database_path,self.owner_scope)
                values.extend([('document.local_ocr_ready',True),('document.ocr_endpoint_id',endpoint['endpoint_id']),
                    ('document.ocr_endpoint_version',int(endpoint['version']))])
            except LocalDocumentProviderUnavailable:
                values.append(('document.local_ocr_ready',False))
        return tuple(ArtifactSignal(signal_id=artifact.artifact_id+'-document-'+str(i),
            signal_type=key,value=value,confidence=1.0,evidence_ref=artifact.content_hash,
            producer=self.manifest.identity,warnings=()) for i,(key,value) in enumerate(values))


class LocalDocumentText:
    def __init__(self,database_path,owner_scope,kind):
        self.database_path,self.owner_scope,self.kind=database_path,owner_scope,kind
        self.documents=DocumentExtractionAdapter()
        self.manifest=_manifest('local.'+kind+'-text',CapabilityKind.TRANSFORMER,
            ('artifact.'+kind+'.v1',),('text/plain',),('document_text',),
            permissions=('artifact.derive','artifact.read') if kind in {'pdf.text','office.text'} else ('artifact.derive','artifact.read','media.ocr'))
        signal=('document.office_parser_ready' if kind=='office.text' else
            'document.parser_ready' if kind=='pdf.text' else 'document.local_ocr_ready')
        self.manifest=replace(self.manifest, preconditions=(
            CapabilityPrecondition(precondition_id='available-provider', source=PreconditionSource.SIGNAL,
                key=signal,operator=PreconditionOperator.EQUALS,expected=True),
            *self.manifest.preconditions))
        if kind=='pdf.ocr':
            self.manifest=replace(self.manifest, preconditions=(*self.manifest.preconditions,
                CapabilityPrecondition(precondition_id='page-renderer', source=PreconditionSource.SIGNAL,
                    key='document.render_ready',operator=PreconditionOperator.EQUALS,expected=True)))
        if kind not in {'pdf.text','office.text'}:
            # The existing local Umi adapter runs four CPU threads and declares
            # a 2 GiB engine ceiling; do not advertise the PDF parser's budget.
            self.manifest=replace(self.manifest,
                cost=replace(self.manifest.cost,cpu_units=4,memory_mb=2048),
                runtime=replace(self.manifest.runtime,max_memory_mb=2048))

    def transform(self,*,step,inputs,contents,deadline):
        try:
            return self._transform(step=step,inputs=inputs,contents=contents,deadline=deadline)
        except (LocalDocumentProviderUnavailable, subprocess.TimeoutExpired) as exc:
            if self.kind not in {'image.ocr', 'pdf.ocr'}:
                raise
            # This local adapter only reads input and returns bytes. A completed
            # subprocess.run timeout has killed/waited for its owned process.
            # No output has reached the sole derived Artifact writer yet.
            raise LocalDerivationNotApplied(type(exc).__name__ + ':' + str(exc)[:240]) from exc

    def _transform(self,*,step,inputs,contents,deadline):
        if (step.capability_id!=self.manifest.capability_id or len(inputs)!=1 or len(contents)!=1
                or inputs[0].owner_scope!=self.owner_scope or datetime.now(timezone.utc)>=deadline):
            raise LocalDocumentProviderUnavailable('local document execution binding changed')
        raw=contents[0];parts=[]
        if self.kind in {'pdf.text','office.text'}:
            media_type = ('application/pdf' if self.kind == 'pdf.text' else self.documents.detect_office_type(raw))
            if media_type is None:
                raise LocalDocumentProviderUnavailable('Office package has no unique supported document root')
            extracted=self.documents.extract(raw, media_type)
            if extracted.status!='ok' or not extracted.text.strip() or extracted.quality['ocr_recommended']:
                raise LocalDocumentProviderUnavailable('Document text does not meet the parser coverage floor')
            text=extracted.text
        else:
            raise LocalDocumentProviderUnavailable('No bundled local OCR engine')
        if not text.strip():
            raise LocalDerivationNoText('NO_EXTRACTABLE_TEXT')
        return TransformEffectResult(content=text.encode('utf-8'),output_contracts=('text/plain',),region_map_ref=None)


class ModelDocumentText(LocalDocumentText):
    """Explicitly injected model OCR; the manifest declares content disclosure."""

    def __init__(self,database_path,owner_scope,kind,model_ocr):
        super().__init__(database_path,owner_scope,kind)
        self.model_ocr=model_ocr
        self.manifest=replace(self.manifest,capability_id='model.'+kind+'-text',
            plugin=replace(self.manifest.plugin,plugin_id='model.document-content',provider='model'),
            preconditions=tuple(replace(condition,key='document.model_ocr_ready')
                if condition.key=='document.local_ocr_ready' else condition
                for condition in self.manifest.preconditions),
            security=replace(self.manifest.security,side_effect_class=SideEffectClass.EXTERNAL_READ,
                data_egress='CONTENT',sandbox_profile='model-document-content'),
            cost=replace(self.manifest.cost,cpu_units=1,memory_mb=256),
            runtime=replace(self.manifest.runtime,determinism='NONDETERMINISTIC',max_memory_mb=512))

    def transform(self,*,step,inputs,contents,deadline):
        if (step.capability_id!=self.manifest.capability_id or len(inputs)!=1 or len(contents)!=1
                or inputs[0].owner_scope!=self.owner_scope or datetime.now(timezone.utc)>=deadline
                or not model_ocr_ready(self.model_ocr)):
            raise LocalDocumentProviderUnavailable('model document execution binding changed')
        raw=contents[0]
        images=[{'page':1,'content':raw}]
        if self.kind=='pdf.ocr':
            parsed=self.documents.extract(raw,'application/pdf')
            count=int(parsed.quality['page_count'])
            if not 1<=count<=512:
                raise LocalDocumentProviderUnavailable('PDF page count is unavailable or outside OCR bounds')
            images=(self.documents.render_pages(raw,[number])[0] for number in range(1,count+1))
        parts=[]
        for page in images:
            remaining=(deadline-datetime.now(timezone.utc)).total_seconds()
            if remaining<=0 or not model_ocr_ready(self.model_ocr):
                raise LocalDocumentProviderUnavailable('model OCR deadline or availability changed')
            result=self.model_ocr.transcribe(page['content'],
                'image/png' if self.kind=='pdf.ocr' else inputs[0].media_claims[0],
                timeout_seconds=remaining)
            if not isinstance(result,dict) or type(result.get('text')) is not str:
                raise LocalDocumentProviderUnavailable('model OCR returned no typed text')
            transcript=result['text'].strip()
            description=(result.get('image_description') or '').strip()
            if description:
                parts.append((('可见文字：\n'+transcript+'\n\n') if transcript else '')+'画面描述：\n'+description)
            elif transcript:
                parts.append(transcript)
        text='\n\n'.join(parts)
        if not text:
            from src.application.artifacts.ports import ExternalReadDerivationNoText
            raise ExternalReadDerivationNoText('NO_EXTRACTABLE_TEXT')
        return TransformEffectResult(content=text.encode('utf-8'),output_contracts=('text/plain',),region_map_ref=None)


class DocumentTextQuality:
    manifest=_manifest('local.document-text-quality',CapabilityKind.VERIFIER,
        ('text/plain',),('quality.report.v1',),('document_text_verified','quality_report'),permissions=('artifact.read',))

    def verify(self,*,artifact,goal,content,deadline):
        text=content.decode('utf-8',errors='strict')
        accepted=bool(text.strip()) and datetime.now(timezone.utc)<deadline
        supported=all(name=='text_validity' for name,_ in goal.quality_floor)
        accepted=accepted and supported
        return QualityReport(artifact_ref=artifact,verifier=self.manifest.identity,
            dimensions=(('text_validity',1.0 if accepted else 0.0),),
            decision=QualityDecision.ACCEPT if accepted else QualityDecision.PARTIAL,
            evidence_refs=('utf8-text:0-'+str(len(content)),),
            missing_effects=() if accepted else ('document_text',),
            limitations=() if accepted else ('no_current_extracted_text_or_unmeasured_quality',))


def document_content_plugins(database_path,owner_scope,model_ocr=None):
    from backend.specialist_only_profile import forbidden_tool
    kinds = ('pdf.text', 'office.text')
    return (DocumentContentInspector(database_path,owner_scope,model_ocr),
        *(LocalDocumentText(database_path,owner_scope,kind) for kind in kinds),
        *(ModelDocumentText(database_path,owner_scope,kind,model_ocr)
          for kind in ('pdf.ocr','image.ocr') if model_ocr is not None and not forbidden_tool('media.ocr')),
        DocumentTextQuality())

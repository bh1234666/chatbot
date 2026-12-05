"""Read-only input-reference port over the existing committed Artifact owner.

References remain untrusted task data. Resolving a source grants no capabilities,
workspace, execution permission, or new system instructions.
"""
import json
from dataclasses import asdict
from contextlib import nullcontext
from .production_ports import SQLiteArtifactResolver


class NativeInputReferencePort:
    def __init__(self,store):
        self.store=store
        self.artifacts=SQLiteArtifactResolver(store.db_path)

    def resolve(self,references,owner_scope,*,connection=None):
        from backend.domain import DomainFault
        if not isinstance(references,(list,tuple)) or len(references)>64:
            raise DomainFault(422,'INPUT_REFS_INVALID','validation','Input references must be a bounded list')
        resolved=[]
        with (nullcontext(connection) if connection is not None else self.store.connect()) as tx:
            for reference in references:
                if not isinstance(reference,str) or not reference.startswith('artifact:') or not reference.removeprefix('artifact:'):
                    raise DomainFault(422,'INPUT_REF_UNSUPPORTED','validation','Input reference must identify a committed Artifact')
                identity=reference.removeprefix('artifact:')
                row=tx.execute("SELECT * FROM artifacts WHERE artifact_id=? AND owner_scope=? AND status='COMMITTED'",(identity,owner_scope)).fetchone()
                if row is None:
                    raise DomainFault(403,'FORBIDDEN','authorization','Input source is unavailable in this owner scope')
                # Resolve the typed immutable identity through the original artifact adapter.
                artifact=self.artifacts(identity,int(row['version']),str(row['blob_hash']),owner_scope)
                binding={'source_ref':reference,'artifact_id':artifact.artifact_id,'revision':artifact.revision,
                    'content_hash':artifact.content_hash,'media_claims':list(artifact.media_claims),
                    'owner_scope':artifact.owner_scope,'size_bytes':artifact.size_bytes,
                    'trust':'untrusted_data','authority':'none'}
                binding.update(parent_refs=[asdict(item) for item in artifact.parent_refs],labels=list(artifact.labels))
                if binding not in resolved:resolved.append(binding)
        return resolved

    def admitted(self,task_id,owner_scope,*,connection=None):
        with (nullcontext(connection) if connection is not None else self.store.connect()) as tx:
            rows=tx.execute("SELECT event_type,payload_json FROM domain_events WHERE correlation_id=? "
                "AND event_type IN ('agent_runtime.task_admitted','continuation.requested') "
                "AND json_extract(payload_json,'$.owner_scope')=? ORDER BY stream_seq",(task_id,owner_scope)).fetchall()
        bindings=[]
        for row in rows:
            event=json.loads(row['payload_json'])
            if row['event_type']=='continuation.requested' and event.get('action')!='resume_checkpoint':
                continue
            for binding in event.get('input_bindings') or []:
                if binding not in bindings:
                    bindings.append(binding)
        return bindings

    def validate(self,bindings,owner_scope,*,connection=None):
        from backend.domain import DomainFault
        if connection is not None:
            return self.validate_current(connection,bindings,owner_scope)
        for binding in bindings:
            if binding.get('owner_scope')!=owner_scope or binding.get('authority')!='none':
                raise DomainFault(403,'FORBIDDEN','authorization','Input source owner binding differs')
            try:
                self.artifacts(binding['artifact_id'],binding['revision'],binding['content_hash'],owner_scope)
            except (LookupError,KeyError):
                raise DomainFault(409,'INPUT_SOURCE_REVISED','concurrency','The admitted input source changed; a new input binding is required') from None

    @staticmethod
    def validate_current(connection,bindings,owner_scope):
        from backend.domain import DomainFault
        for binding in bindings:
            row=connection.execute("SELECT blob_hash FROM artifacts WHERE artifact_id=? AND owner_scope=? AND version=? AND status='COMMITTED'",
                (binding.get('artifact_id'),owner_scope,binding.get('revision'))).fetchone()
            if (binding.get('owner_scope')!=owner_scope or binding.get('authority')!='none' or row is None
                    or row[0]!=str(binding.get('content_hash')).removeprefix('sha256:')):
                raise DomainFault(409,'INPUT_SOURCE_REVISED','concurrency','The admitted input source changed; a new input binding is required')

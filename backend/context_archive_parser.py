"""Bounded full-coverage parser for task history Artifacts only.

Existing parsers and trust/authority owners remain in place for all other kinds.
"""
from datetime import datetime,timezone
import hashlib
from src.application.retrieval.ports import ParserBlock
from src.domain.retrieval import SourceSpan,ValidationError,canonical_hash

class ContextArchiveParser:
    CHUNK_BYTES=2400
    def __init__(self,store,fallback):self.store,self.fallback=store,fallback
    def parse(self,*,job,source,content,byte_limit,output_limit,deadline,policy_version):
        archive=False
        if str(getattr(source.kind,'value',source.kind))=='knowledge_artifact' and source.domain_id=='tool_log':
            with self.store.connect() as c:
                archive=c.execute("SELECT 1 FROM artifacts a JOIN artifact_metadata m ON a.artifact_id=m.artifact_id WHERE a.artifact_id=? AND a.owner_scope=? AND a.status='COMMITTED' AND m.producer='context-history-rag'",(source.source_ref,source.owner_scope.value)).fetchone() is not None
        if not archive:
            return self.fallback.parse(job=job,source=source,content=content,byte_limit=byte_limit,output_limit=output_limit,deadline=deadline,policy_version=policy_version)
        if not content or len(content)>byte_limit or datetime.now(timezone.utc)>=deadline:
            raise ValidationError('context archive byte or deadline bound exceeded')
        content.decode('utf-8',errors='strict')
        blocks=[];start=0
        fingerprint=canonical_hash([policy_version,'context-history-utf8-2400-v1'])
        while start<len(content):
            if datetime.now(timezone.utc)>=deadline:raise ValidationError('context archive parsing deadline exceeded')
            end=min(len(content),start+self.CHUNK_BYTES)
            while end<len(content) and content[end]&0xC0==0x80:end-=1
            if end<=start:raise ValidationError('context archive UTF8 boundary failed')
            piece=content[start:end];text=piece.decode('utf-8')
            if text.strip():
                blocks.append(ParserBlock(len(blocks),text,'text',None,fingerprint,SourceSpan('byte',start,end,hashlib.sha256(piece).hexdigest())))
            start=end
            if len(blocks)>output_limit:raise ValidationError('context archive block bound exceeded')
        if not blocks:raise ValidationError('context archive has no searchable text')
        return tuple(blocks)

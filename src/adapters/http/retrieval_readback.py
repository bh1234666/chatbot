"""Closed RAG read DTOs produced by RetrievalHub and its runtime call graph.

The old generated 1.0 list summaries predated the management UI's actual item
readback. Declare those original owner projections without dropping their data
or relaxing the contract boundary for unknown fields.
"""
from copy import deepcopy


def _object(properties):
    return {'type':'object','additionalProperties':False,
            'properties':properties,'required':list(properties)}


_TEXT={'type':'string'}
_ID={'type':'string','minLength':1,'maxLength':500}
_INT={'type':'integer','minimum':0}
_VERSION={'type':'integer','minimum':1}
_HASH={'type':'string','pattern':'^[a-f0-9]{64}$'}
_BOOL={'type':'boolean'}
_NULL_ID={'type':['string','null'],'minLength':1,'maxLength':500}
_NULL_INT={'type':['integer','null'],'minimum':0}
_RESOURCE={'resource_id':_ID,'version':_VERSION,'deployment_id':_ID,
           'owner_scope':_ID,'domain_id':_ID}
_SOURCE=_object({**_RESOURCE,'kind':{'const':'retrieval_source'},
    'state':{'enum':['registered','index_required','active','stale','tombstoned','deleted','error']},
    'source_kind':{'enum':['memory_record','knowledge_artifact','tool_log','project_document']},
    'source_version':_VERSION,'content_hash':_HASH,'byte_count':_INT,
    'mime':{'type':'string','minLength':1,'maxLength':200},'fingerprint':_HASH})
_JOB=_object({**_RESOURCE,'kind':{'const':'retrieval_job'},
    'state':{'enum':['queued','leased','running','checkpointed','succeeded','failed','canceled']},
    'attempt':_INT,'activation_epoch':_INT,'lease_epoch':_INT,'fencing_token':_INT,
    'deadline_at':{'type':['string','null'],'format':'date-time'},'fingerprint':_HASH})
_INDEX=_object({**_RESOURCE,'kind':{'const':'retrieval_index'},
    'state':{'enum':['absent','building','ready','degraded','rebuilding','compacting','failed','retired','deleted']},
    'generation':_INT,'active':_BOOL,'embedding_fingerprint':_HASH,'dimensions':_INT,
    'source_watermark':_INT,'activation_epoch':_INT})
_DOMAIN=_object({'domain_id':_ID,'version':_VERSION,'state':{'enum':['active','disabled']},
    'index_id':_NULL_ID,'active_generation':_NULL_INT,'readiness':{'enum':['ready','not_ready']}})
_READINESS=_object({'kind':{'const':'retrieval_readiness'},'resource_id':{'const':'retrieval'},
    'version':_VERSION,'state':{'enum':['ready','degraded','not_ready']},
    'deployment_id':_ID,'owner_scope':_ID,'database_version':_INT,'schema_version':_INT,
    'migration_id':_ID,**{key:_BOOL for key in ['migration_checksum_valid','fts5_ready','vector_ready',
        'embedding_ready','parser_ready','active_generation_ready','recovery_ready','redaction_ready']},
    'degraded_reasons':{'type':'array','maxItems':16,'items':{'type':'string','minLength':1,'maxLength':200}},
    'fingerprint':_HASH})


def _list(kind,item,limit=None):
    items={'type':'array','items':item}
    if limit is not None:items['maxItems']=limit
    return _object({'kind':{'const':kind},'version':_VERSION,'items':items,'next_cursor':{'type':'null'}})


READBACK_SCHEMAS={
    '/api/retrieval/sources':_list('retrieval_sources',_SOURCE,200),
    '/api/retrieval/sources/{source_id}':_SOURCE,
    '/api/retrieval/jobs':_list('retrieval_jobs',_JOB,200),
    '/api/retrieval/jobs/{job_id}':_JOB,
    '/api/retrieval/domains':_list('retrieval_domains',_DOMAIN),
    '/api/retrieval/indexes':_list('retrieval_indexes',_INDEX,200),
    '/api/retrieval/indexes/{index_id}':_INDEX,
    '/api/retrieval/readiness':_READINESS,
}


def declare_retrieval_readback(row):
    schema=READBACK_SCHEMAS.get(row['path']) if row['method'].upper()=='GET' else None
    if schema is None:return
    # Keep the original exact envelope, permissions, headers, errors and route ID.
    row['response']['schema']['properties']['data']=deepcopy(schema)

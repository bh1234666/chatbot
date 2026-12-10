"""Navigate current Dream nodes to original Memory citations; summaries are never returned as facts."""
import json
import uuid
from .domain import DomainFault
from src.adapters.sqlite.rag_runtime_ports import SQLiteRAGSecurityTransactionAdapter
from src.adapters.sqlite.repository import SQLiteStorageUnitOfWork
from src.domain.storage import OwnerScope, RetrievalNamespace
from src.domain.storage.errors import StorageError


def resolve(tx, store, principal, reference, allowed):
    if not tx.in_transaction:
        tx.execute('BEGIN')
        try:
            return resolve(tx,store,principal,reference,allowed)
        finally:
            tx.rollback()
    parts = reference.split(':')
    if len(parts) != 3 or parts[0] != 'dream-memory':
        return None
    grant = tx.execute("SELECT capabilities_json FROM principals WHERE principal_id=? AND owner_scope=? "
                       "AND status='ACTIVE'",(principal.principal_id,principal.owner_scope)).fetchone()
    if not grant or not {'retrieval.domain_query','retrieval.domain.select','retrieval.domain:memory'} <= set(json.loads(grant[0])):
        return None
    node_id, citation_id = parts[1:]
    ns = RetrievalNamespace(store.deployment_id, OwnerScope(principal.owner_scope), 'memory')
    node = tx.execute("SELECT data_json FROM kb_nodes WHERE owner_scope=? AND node_id=? "
        "AND producer='retrieval-memory-tree'", (principal.owner_scope,node_id)).fetchone()
    if not node: return None
    data = json.loads(node[0])
    if (data['deployment_id'] != ns.deployment_id or data['domain_id'] != 'memory' or data['stale']
            or data['ineligible'] or citation_id not in data['citation_ids'].split('\n')):
        return None
    with SQLiteStorageUnitOfWork(store.db_path,connection=tx) as storage:
        if storage.memory_tree_version(namespace=ns) != data['tree_version']:
            return None
        try:
            citation = storage.retrieval_citation(namespace=ns,citation_id=citation_id)
        except StorageError:
            return None
        if citation is None: return None
    row = tx.execute("SELECT m.memory_id,m.version,m.status FROM memory_retrieval_bindings b JOIN memories m "
        "USING(owner_scope,memory_id) WHERE b.source_id=? AND b.owner_scope=? AND b.status='ACTIVE' "
        "AND m.status='COMMITTED'", (citation.source_id,principal.owner_scope)).fetchone()
    if row and (allowed is None or row['memory_id'] in allowed):
        return dict(row)
    return None


def navigate(bridge,principal,query,limit,allowed):
    with bridge.store.connect() as tx:
        head=tx.execute("SELECT public_json FROM retrieval_projections WHERE deployment_id=? AND owner_scope=? "
            "AND projection_kind='memory_tree_head' AND resource_id='memory-tree:memory'",
            (bridge.store.deployment_id,principal.owner_scope)).fetchone()
    root=json.loads(head[0]).get('root_node_id') if head else None
    result={'source_kind':'committed_memory','matching':'dream_tree_navigation','items':[]}
    if not root or allowed == set(): return result
    key='memory-tree-search-'+uuid.uuid4().hex
    body={'request_id':key,'query_text':query,'query_intent':'memory_tree_navigation','domains':['memory'],
        'top_k':50,'per_domain_limit':100,'metadata_filter':{**dict.fromkeys(
        ('operation_id','event_type','correlation_id','tool_id')), 'source_ids':[],'source_kinds':['memory_record']},
        'tree_selector':{'root_node_id':root,'parent_node_id':None,'max_depth':2,'include_ancestors':False,
        'include_children':True},'generation_policy':'active_ready','exact_generations':[],'retrieval_mode':'vector',
        'allow_degraded_full_text':False,'minimum_score':0.0,'context_budget_tokens':5000,'deadline_ms':5000}
    try:
        response=bridge.query_adapter.handle(principal_id=principal.principal_id,owner_scope=principal.owner_scope,
            headers={'X-Contract-Version':'1.0','X-CSRF-Token':principal.csrf_token or 'memory-tree-navigation',
            'Idempotency-Key':key},body=body)
        with bridge.store.connect() as tx:
            tx.execute('BEGIN')
            SQLiteRAGSecurityTransactionAdapter(bridge.store).authorize_query_replay_readonly(tx,
                principal_id=principal.principal_id,owner_scope=principal.owner_scope,request=body,response=response)
            seen=set()
            for hit in response['data']['hits']:
                node=hit.get('memory_tree') or {}
                if node.get('depth',0)<1 or node.get('root_node_id')!=root: continue
                row=tx.execute('SELECT data_json FROM kb_nodes WHERE owner_scope=? AND node_id=?',
                               (principal.owner_scope,node['node_id'])).fetchone()
                if not row: continue
                for citation_id in json.loads(row[0])['citation_ids'].split('\n'):
                    ref='dream-memory:'+node['node_id']+':'+citation_id
                    memory=resolve(tx,bridge.store,principal,ref,allowed)
                    if memory and memory['memory_id'] not in seen:
                        seen.add(memory['memory_id'])
                        result['items'].append({**memory,'source_ref':'memory:'+memory['memory_id'],
                            'navigation_ref':ref,'next_call':{'tool_id':'memory.retrieve','arguments':{
                                'source_ref':ref,'part':'memory'}}})
                        if len(seen)>=limit: return result
    except Exception as exc:
        raise DomainFault(403,'MEMORY_RETRIEVAL_DENIED','authorization','Memory tree navigation unavailable') from exc
    return result

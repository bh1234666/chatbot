"""Exact snapshot and conservative navigation-DAG cleanup contracts."""
from dataclasses import dataclass
import hashlib
import json

from .errors import StorageConflict, StorageValidationError
from .model import OwnerScope, exact_int, exact_string


def canonical(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"))


@dataclass(frozen=True,slots=True)
class KnowledgeGraphRecord:
    kind: str
    record_json: str

    def __post_init__(self):
        if self.kind not in {'node','edge'} or type(self.record_json) is not str:
            raise StorageValidationError('Knowledge record must have an exact kind and immutable JSON')
        row=json.loads(self.record_json)
        if type(row) is not dict or type(row.get('watermark')) is not str:
            raise StorageValidationError('Knowledge record must retain its source watermark')
        exact_int(row.get('version'),'record version',minimum=1)
        exact_string(row.get(self.kind+'_id'),'record id')
        if type(row.get('data_json')) is not str or type(row.get('producer')) is not str:
            raise StorageValidationError('Knowledge record source identity is incomplete')

    @property
    def row(self):return json.loads(self.record_json)

    @property
    def data(self):
        value=json.loads(self.row['data_json'])
        return dict(value) if isinstance(value,list) else value


@dataclass(frozen=True,slots=True)
class KnowledgeGraphSnapshot:
    deployment_id: str
    owner_scope: OwnerScope
    records: tuple[KnowledgeGraphRecord,...]
    heads_json: str
    pages: int

    def __post_init__(self):
        exact_string(self.deployment_id,'deployment_id')
        if type(self.owner_scope) is not OwnerScope or type(self.records) is not tuple:
            raise StorageValidationError('Knowledge snapshot scope and records must be exact')
        exact_int(self.pages,'pages',minimum=1)
        if len(self.records)>10000 or any(type(record) is not KnowledgeGraphRecord for record in self.records):
            raise StorageValidationError('Knowledge snapshot exceeds its complete record bound')
        if any(record.row['owner_scope']!=self.owner_scope.value for record in self.records):
            raise StorageConflict('Knowledge record escaped snapshot owner')
        if type(json.loads(self.heads_json)) is not list:
            raise StorageValidationError('Knowledge graph heads must be a complete array')

    @property
    def fingerprint(self):
        return hashlib.sha256(canonical([self.deployment_id,self.owner_scope.value,
            [(r.kind,r.record_json) for r in self.records],self.heads_json]).encode()).hexdigest()


@dataclass(frozen=True,slots=True)
class MemoryDAGCleanupPlan:
    snapshot: KnowledgeGraphSnapshot
    authority_json: str
    invalid_node_ids: tuple[str,...]
    invalid_edge_ids: tuple[str,...]
    policy_version: str = 'memory-navigation-dag-v1'

    @property
    def fingerprint(self):
        return hashlib.sha256(canonical([self.snapshot.fingerprint,self.authority_json,
            self.invalid_node_ids,self.invalid_edge_ids,self.policy_version]).encode()).hexdigest()


def plan_memory_dag_cleanup(snapshot,authority_json,invalid_nodes):
    """Prove the retained producer's graph; never guess which semantic edge to cut."""
    if type(snapshot) is not KnowledgeGraphSnapshot:
        raise StorageValidationError('DAG cleanup requires a complete original snapshot')
    nodes,edges={},{}
    for record in snapshot.records:
        row,data=record.row,record.data
        if (row['producer']!='retrieval-memory-tree' or type(data) is not dict
                or data.get('deployment_id')!=snapshot.deployment_id or not data.get('domain_id')):
            raise StorageConflict('DAG cleanup only supports retrieval-memory-tree producer with exact namespace')
        identity=row[record.kind+'_id']
        selected=nodes if record.kind=='node' else edges
        if identity in selected:raise StorageConflict('DAG snapshot contains duplicate identity')
        selected[identity]=(row,data)
    invalid=set(invalid_nodes)
    if not invalid<=set(nodes):raise StorageConflict('DAG authority escaped the complete snapshot')
    active={key for key,(_,data) in nodes.items() if not data.get('stale') and not data.get('ineligible')}
    heads={}
    for row in json.loads(snapshot.heads_json):
        data=json.loads(row['public_json'])
        domain=data.get('domain_id')
        if (not domain or domain in heads or row['deployment_id']!=snapshot.deployment_id
                or row['owner_scope']!=snapshot.owner_scope.value
                or row['resource_id']!='memory-tree:'+domain or row['version']!=data.get('tree_version')):
            raise StorageConflict('DAG domain head identity is inconsistent')
        heads[domain]=data
        current={key for key,(_,node) in nodes.items()
            if node['domain_id']==domain and node.get('tree_version')==data.get('tree_version')}
        if (type(data.get('node_count')) is not int or data['node_count']!=len(current)
                or (current and data.get('root_node_id') not in current)
                or (not current and data.get('root_node_id'))):
            raise StorageConflict('DAG current head does not describe the complete retained node set')
    for identity in active:
        data=nodes[identity][1];head=heads.get(data['domain_id'])
        if (head is None or head.get('tree_version')!=data.get('tree_version')
                or head.get('root_node_id')!=data.get('root_node_id')
                or head.get('rebuild_watermark')!=data.get('rebuild_watermark')):
            raise StorageConflict('Navigation DAG node is not bound to the original current tree head')
    # Validate structure before applying authority-driven invalidation: an
    # unrelated missing/cyclic edge cannot be hidden by a source becoming stale.
    adjacency={key:[] for key in active}; indegree={key:0 for key in active}
    invalid_edges=set();parents={}
    for identity,(row,data) in edges.items():
        if data.get('stale') or data.get('ineligible'):continue
        left,right=row['from_node_id'],row['to_node_id']
        if left not in nodes or right not in nodes:
            raise StorageConflict('DAG has a dangling endpoint; evidence-preserving repair is not determined')
        a,b=nodes[left][1],nodes[right][1]
        if a['domain_id']!=data['domain_id'] or b['domain_id']!=data['domain_id']:
            raise StorageConflict('DAG edge crosses an original domain')
        if left not in active or right not in active or left in invalid or right in invalid:
            invalid_edges.add(identity)
        if left in active and right in active:
            adjacency[left].append(right);indegree[right]+=1
            parents.setdefault(right,[]).append(left)
    queue=sorted(key for key,value in indegree.items() if value==0)
    cursor=0
    while cursor<len(queue):
        node=queue[cursor];cursor+=1
        for other in adjacency[node]:
            indegree[other]-=1
            if indegree[other]==0:queue.append(other)
    if cursor!=len(active):
        raise StorageConflict('DAG cycle witness: '+','.join(sorted(k for k,v in indegree.items() if v)[:8]))
    for identity in active:
        _,data=nodes[identity]
        parent=data.get('parent_node_id') or None
        if parent is None:
            if data.get('root_node_id')!=identity or data.get('depth')!=0:
                raise StorageConflict('Navigation DAG root identity is inconsistent')
        elif parent not in nodes or data.get('root_node_id')!=nodes[parent][1].get('root_node_id') \
                or data.get('depth')!=nodes[parent][1].get('depth',-2)+1:
            raise StorageConflict('Navigation DAG parent/depth identity is inconsistent')
        if ((parent in active and parents.get(identity)!=[parent])
                or (parent is None and parents.get(identity))):
            raise StorageConflict('Navigation DAG edge differs from its declared parent')
    return MemoryDAGCleanupPlan(snapshot,authority_json,tuple(sorted(invalid&active)),tuple(sorted(invalid_edges)))


__all__=['KnowledgeGraphRecord','KnowledgeGraphSnapshot','MemoryDAGCleanupPlan','plan_memory_dag_cleanup']


@dataclass(frozen=True,slots=True)
class KnowledgeSaliencePlan:
    authority: MemoryDAGCleanupPlan
    as_of: str
    mutations_json: str
    policy_version: str = 'source-recency-half-life-30d-v1'

    @property
    def snapshot(self):return self.authority.snapshot

    @property
    def fingerprint(self):
        return hashlib.sha256(canonical([self.authority.fingerprint,self.as_of,self.mutations_json,self.policy_version]).encode()).hexdigest()


def plan_knowledge_salience(authority,as_of):
    """Absolute source recency, never repeated multiplicative decay on retries."""
    from datetime import datetime,timezone
    from math import exp,log
    if type(authority) is not MemoryDAGCleanupPlan:
        raise StorageValidationError('Salience requires original graph and citation authority')
    observed=datetime.fromisoformat(as_of.replace('Z','+00:00'))
    if observed.tzinfo is None:raise StorageValidationError('Salience clock must be timezone-aware')
    sources={node:(valid,dependencies) for node,valid,dependencies in json.loads(authority.authority_json)}
    mutations=[]
    for record in authority.snapshot.records:
        if record.kind!='node' or record.data.get('stale') or record.data.get('ineligible'):continue
        identity=record.row['node_id'];valid,dependencies=sources[identity]
        if not valid:raise StorageConflict('Salience source authority is no longer current')
        anchors=[]
        for dependency in dependencies:
            if isinstance(dependency,list) and len(dependency)==4 and isinstance(dependency[1],dict):
                source=dependency[1]
                anchor=source.get('updated_at') or source.get('created_at')
                if not anchor:raise StorageConflict('Salience source has no original timestamp')
                point=datetime.fromisoformat(anchor.replace('Z','+00:00'))
                if point.tzinfo is None:raise StorageConflict('Salience source time is not timezone-aware')
                anchors.append((point,source['source_id'],source.get('source_version')))
        if not anchors:raise StorageConflict('Salience node has no original cited source')
        anchor=max(x[0] for x in anchors)
        age=max(0.0,(observed-anchor).total_seconds())
        score=round(exp(-log(2)*age/(30*86400)),8)
        metadata={'policy':'source-recency-half-life-30d-v1','as_of':as_of,
            'anchor':anchor.astimezone(timezone.utc).isoformat(),'half_life_days':30,
            'source_versions':sorted({(x[1],x[2]) for x in anchors}),
            'authority_sha256':hashlib.sha256(authority.authority_json.encode()).hexdigest()}
        mutations.append({'kind':'node','id':identity,'salience':score,'salience_provenance':metadata})
    return KnowledgeSaliencePlan(authority,as_of,canonical(mutations))


@dataclass(frozen=True, slots=True)
class KnowledgeEdgeRefinePlan:
    authority: MemoryDAGCleanupPlan
    mutations_json: str
    policy_version: str = 'citation-supported-navigation-v1'

    @property
    def snapshot(self):return self.authority.snapshot

    @property
    def fingerprint(self):
        return hashlib.sha256(canonical([self.authority.fingerprint,
            self.mutations_json,self.policy_version]).encode()).hexdigest()


def plan_knowledge_edge_refine(authority):
    """Reweight original navigation edges from live shared citation support.

    A memory-tree parent edge is structural authority, not a redundant semantic
    edge. Never cut it merely because another semantic path appears possible.
    Source revocation remains handled by the preceding DAG cleanup transaction.
    """
    if type(authority) is not MemoryDAGCleanupPlan:
        raise StorageValidationError('Edge refinement requires citation authority')
    valid={identity for identity,current,_ in json.loads(authority.authority_json) if current}
    nodes={record.row['node_id']:record.data for record in authority.snapshot.records if record.kind=='node'}
    mutations=[]
    for record in authority.snapshot.records:
        row,data=record.row,record.data
        if record.kind!='edge' or data.get('stale') or data.get('ineligible'):continue
        left,right=row['from_node_id'],row['to_node_id']
        if left not in valid or right not in valid:
            raise StorageConflict('Refine requires source-invalid edges to be cleaned first')
        parent,child=nodes[left],nodes[right]
        a,b=set(parent.get('citation_ids','').split('\n'))-{''},set(child.get('citation_ids','').split('\n'))-{''}
        if not b or not b<=a:
            raise StorageConflict('Navigation edge child citations escape parent authority')
        weight=round(len(b)/len(a)*min(float(parent.get('salience',1)),float(child.get('salience',1))),8)
        mutations.append({'kind':'edge','id':row['edge_id'],'navigation_weight':weight,
            'edge_refinement':{'policy':'citation-supported-navigation-v1',
                'shared_citation_ids':sorted(a&b),'parent_citation_count':len(a),
                'child_citation_count':len(b),'child_salience':child.get('salience',1),
                'authority_sha256':hashlib.sha256(authority.authority_json.encode()).hexdigest()}})
    return KnowledgeEdgeRefinePlan(authority,canonical(mutations))

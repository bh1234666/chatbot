"""Original Dream input and commit adaptation for the supported navigation DAG."""
from datetime import datetime,timezone
import json

from src.adapters.sqlite.repository import SQLiteStorageUnitOfWork
from src.application.storage.retrieval import RetrievalStorageService,RetrievalMutationContext
from src.domain.storage import OwnerScope,RetrievalNamespace,StoragePrincipal,StorageConflict
from .dream_memory_tree import DreamMemoryTreeBridge


def project_knowledge_inputs(store,connection,work,*,page_size=128,max_records=10000):
    """Read a finite complete snapshot; never replace source watermark with task watermark."""
    started=not connection.in_transaction
    if started:connection.execute('BEGIN')
    try:
        with SQLiteStorageUnitOfWork(store.db_path,connection=connection) as tx:
            snapshot=tx.knowledge_graph_snapshot(deployment_id=store.deployment_id,
                owner_scope=OwnerScope(work['target_scope']),page_size=page_size,max_records=max_records)
        items=[]
        for record in snapshot.records:
            row=record.row
            item={**record.data,'kind':record.kind,record.kind+'_id':row[record.kind+'_id'],
                'version':row['version'],'watermark':row['watermark'],'task_watermark':work['watermark'],
                'source_record':row,'supersedes':json.loads(row['supersedes_json'])}
            if record.kind=='edge':item.update(from_node_id=row['from_node_id'],to_node_id=row['to_node_id'])
            items.append(item)
        if items:return items
        # Preserve the original fallback as unadmitted input, not a graph row.
        rows=connection.execute("SELECT * FROM memories WHERE owner_scope=? AND status='COMMITTED' "
            "AND kind IN ('kb_node','kb_edge') ORDER BY memory_id LIMIT ?",
            (work['target_scope'],max_records+1)).fetchall()
        if len(rows)>max_records:raise StorageConflict('Complete knowledge Memory snapshot exceeds its declared bound')
        for row in rows:
            data=json.loads(row['payload_json']);kind='edge' if row['kind']=='kb_edge' else 'node'
            items.append({**data,'kind':kind,kind+'_id':str(data.get(kind+'_id') or row['memory_id']),
                'version':row['version'],'watermark':data.get('watermark'),
                'task_watermark':work['watermark'],'source_record':dict(row),
                'supersedes':list(data.get('supersedes') or []),'graph_admitted':False})
        return items
    finally:
        if started:connection.rollback()


class DreamKnowledgeBridge:
    def __init__(self,standard):
        self.standard,self.store=standard,standard.store
        self.original=DreamMemoryTreeBridge(standard)

    def _fence(self,connection,work):
        current=self.original._fence(connection,work)
        definition=connection.execute('SELECT * FROM maintenance_definitions WHERE definition_id=?',
            (work['definition_id'],)).fetchone()
        if (definition is None or definition['category'] not in {'kb_dag_cleanup','kb_salience_decay','kb_edge_refine'}
                or definition['version']!=work['definition_version'] or definition['status'] not in {'ENABLED','PUBLISHED'}):
            raise StorageConflict('DAG cleanup definition identity changed')
        return current

    def _authorize(self,connection,work,snapshot):
        domains=sorted({record.data['domain_id'] for record in snapshot.records}) or ['memory']
        actors=[self.original._actor(connection,work,domain) for domain in domains]
        if len({typed.principal_id for typed,_ in actors})!=1:
            raise StorageConflict('DAG snapshot crosses the original actor binding')
        return actors[0][0],domains[0]

    def prepare(self,work):
        with self.store.connect() as connection:
            connection.execute('BEGIN')
            self._fence(connection,work)
            with SQLiteStorageUnitOfWork(self.store.db_path,connection=connection) as tx:
                snapshot=tx.knowledge_graph_snapshot(deployment_id=self.store.deployment_id,
                    owner_scope=OwnerScope(work['target_scope']))
                self._authorize(connection,work,snapshot)
                if not snapshot.records and connection.execute("SELECT 1 FROM memories WHERE owner_scope=? "
                        "AND status='COMMITTED' AND kind IN ('kb_node','kb_edge') LIMIT 1",(work['target_scope'],)).fetchone():
                    raise StorageConflict('DAG input contains unadmitted knowledge Memory; graph semantics are not supported')
                plan=tx.memory_dag_cleanup_plan(snapshot)
        checkpoint={'snapshot_hash':snapshot.fingerprint,'plan_hash':plan.fingerprint,
            'source_watermarks':[[r.kind,r.row[r.kind+'_id'],r.row['watermark'],r.row['version']] for r in snapshot.records],
            'task_watermark':work['watermark'],'pages':snapshot.pages,'records':len(snapshot.records),
            'complete_snapshot':True,'supported_producer':'retrieval-memory-tree','policy_version':plan.policy_version}
        with self.store._write_lock,self.store.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            current=self._fence(connection,work)
            progress=json.loads(current['progress_json'] or '{}')
            prior=progress.get('kb_snapshot')
            if prior is not None and (prior['snapshot_hash']!=checkpoint['snapshot_hash'] or prior['plan_hash']!=checkpoint['plan_hash']):
                raise StorageConflict('DAG recovery snapshot/source authority differs from original preparation')
            checkpoint['as_of']=(prior or {}).get('as_of') or datetime.now(timezone.utc).isoformat()
            progress['kb_snapshot']=checkpoint
            connection.execute('UPDATE maintenance_work SET progress_json=? WHERE maintenance_id=?',
                (json.dumps(progress,ensure_ascii=False),work['maintenance_id']))
            connection.commit()
        return plan

    def consume(self,connection,work,plan):
        self._fence(connection,work)
        prior=json.loads(work['progress_json'] or '{}').get('kb_snapshot')
        if prior is None or plan is None or prior['snapshot_hash']!=plan.snapshot.fingerprint or prior['plan_hash']!=plan.fingerprint:
            raise StorageConflict('DAG plan is not bound to the original durable preparation')
        typed,domain=self._authorize(connection,work,plan.snapshot)
        namespace=RetrievalNamespace(self.store.deployment_id,OwnerScope(work['target_scope']),domain)
        storage_actor=StoragePrincipal(self.store.deployment_id,OwnerScope(typed.owner_scope.value),
            typed.principal_id,frozenset({'retrieval.index.write'}))
        request='dag-cleanup:'+work['maintenance_id']
        context=RetrievalMutationContext(namespace,storage_actor,request,request,plan.fingerprint,
            'retrieval.memory_dag.cleanup','memory-dag-cleanup:'+work['target_scope'],datetime.now(timezone.utc))
        uow=SQLiteStorageUnitOfWork(self.store.db_path,connection=connection)
        receipt=dict(RetrievalStorageService(uow).cleanup_memory_dag(context,plan))
        category=connection.execute('SELECT category FROM maintenance_definitions WHERE definition_id=?',
            (work['definition_id'],)).fetchone()['category']
        if category=='kb_dag_cleanup':
            return {'kb_receipt':receipt,'kb_supported_producer':'retrieval-memory-tree',
                'kb_applied_records':receipt['invalidated_nodes']+receipt['invalidated_edges']}
        # Each stage reads the previous stage's result in the same original
        # fenced transaction. No detached writes or synthetic citation records.
        with SQLiteStorageUnitOfWork(self.store.db_path,connection=connection) as tx:
            snapshot=tx.knowledge_graph_snapshot(deployment_id=self.store.deployment_id,
                owner_scope=OwnerScope(work['target_scope']))
            salience=tx.knowledge_salience_plan(snapshot,prior.get('as_of') or context.occurred_at.isoformat())
        request='kb-salience:'+work['maintenance_id']
        salience_context=RetrievalMutationContext(namespace,storage_actor,request,request,salience.fingerprint,
            'retrieval.knowledge_salience.decay','knowledge-salience:'+work['target_scope'],context.occurred_at)
        salience_receipt=dict(RetrievalStorageService(SQLiteStorageUnitOfWork(self.store.db_path,connection=connection))
            .decay_knowledge_salience(salience_context,salience))
        with SQLiteStorageUnitOfWork(self.store.db_path,connection=connection) as tx:
            snapshot=tx.knowledge_graph_snapshot(deployment_id=self.store.deployment_id,
                owner_scope=OwnerScope(work['target_scope']))
            refinement=tx.knowledge_edge_refine_plan(snapshot)
        request='kb-edge-refine:'+work['maintenance_id']
        edge_context=RetrievalMutationContext(namespace,storage_actor,request,request,refinement.fingerprint,
            'retrieval.knowledge_edges.refine','knowledge-edge-refine:'+work['target_scope'],context.occurred_at)
        edge_receipt=dict(RetrievalStorageService(SQLiteStorageUnitOfWork(self.store.db_path,connection=connection))
            .refine_knowledge_edges(edge_context,refinement))
        return {'kb_receipt':receipt,'kb_supported_producer':'retrieval-memory-tree',
                'kb_salience_receipt':salience_receipt,'kb_edge_refine_receipt':edge_receipt,
                'kb_applied_records':receipt['invalidated_nodes']+receipt['invalidated_edges']
                    +salience_receipt['updated_nodes']+edge_receipt['updated_edges']}

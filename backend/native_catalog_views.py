"""Read-only snapshot comparisons using immutable original catalog manifests."""
from dataclasses import asdict
from .native_plugin_catalog import decode_manifest
from src.application.generic_capabilities.catalog.service import CatalogContractService
from src.domain.generic_capabilities.catalog import CatalogContractError


class NativeCatalogTaskViews:
    """Task projections over original owners; a view is never an execution grant."""
    def __init__(self,catalog):
        self.catalog=catalog;self.store=catalog.store

    def _material(self,tx,owner_scope,task_id,snapshot_hash):
        import json
        from datetime import datetime,timezone
        from src.domain.generic_capabilities.catalog import canonical_sha256
        task=tx.execute('SELECT * FROM agent_tasks WHERE deployment_id=? AND owner_scope=? AND task_id=?',
            (self.store.deployment_id,owner_scope,task_id)).fetchone()
        if task is None or task['state'] in {'COMPLETED','FAILED','CANCELLED','CANCELED','STOPPED'}:
            raise CatalogContractError('original active task projection required')
        operation=tx.execute('SELECT status FROM operations WHERE owner_scope=? AND handle_id=?',(owner_scope,task_id)).fetchone()
        if operation is None or operation['status'] in {'completed','failed','cancelled','canceled','stopped','unknown'}:
            raise CatalogContractError('original operation is terminal or unavailable')
        context=self.store.operation_execution_context(owner_scope,task_id,connection=tx)
        if context is None or context.principal is None or context.activation_epoch!=task['activation_epoch']:
            raise CatalogContractError('original admitted authority/epoch unavailable')
        registered=tx.execute('SELECT status FROM principals WHERE principal_id=?',(context.principal.principal_id,)).fetchone()
        if registered is None or registered['status']!='ACTIVE':
            raise CatalogContractError('original principal registration unavailable')
        rows=tx.execute('SELECT snapshot_json FROM generic_capability_snapshots WHERE deployment_id=? AND owner_scope=?',
            (self.store.deployment_id,owner_scope)).fetchall()
        snapshot=next((s for s in (self.catalog._decode_snapshot(json.loads(row[0])) for row in rows) if s.snapshot_hash==snapshot_hash),None)
        now=datetime.now(timezone.utc)
        if snapshot is None or snapshot.owner_scope!=owner_scope or snapshot.revoked_at is not None or (snapshot.expires_at is not None and snapshot.expires_at<=now):
            raise CatalogContractError('current owner-scoped snapshot unavailable')
        if snapshot.catalog_revision!=self.catalog._revision(tx,owner_scope):
            raise CatalogContractError('published catalog snapshot is stale')
        ceiling=json.loads(task['capability_ceiling_json']);budget=json.loads(task['budget_json'])
        if type(ceiling) is not list or any(type(x) is not str for x in ceiling) or type(budget) is not dict:
            raise CatalogContractError('original task ceiling/budget malformed')
        descriptors={}
        for member in snapshot.members:
            stored=self.catalog.read_plugin(owner_scope=owner_scope,plugin_id=member.plugin_id,plugin_version=member.plugin_version)
            if stored is None:raise CatalogContractError('snapshot plugin missing')
            manifest=decode_manifest(stored['manifest'])
            declaration=next((c for c in manifest.capabilities if c.capability_id==member.capability_id and c.capability_version==member.capability_version),None)
            if manifest.fingerprint.fingerprint!=member.plugin_fingerprint or manifest.manifest_hash!=member.manifest_hash:
                raise CatalogContractError('snapshot manifest pin differs')
            if declaration is None or (member.input_schema_hash,member.output_schema_hash,member.parameter_schema_hash,member.configuration_fingerprint,member.readiness_revision)!=(declaration.input_schema.canonical_sha256,declaration.output_schema.canonical_sha256,declaration.parameter_schema.canonical_sha256,manifest.configuration_fingerprint,stored['lifecycle']['revision']):
                raise CatalogContractError('snapshot capability/readiness pin differs')
            factory=self.catalog._resolve(owner_scope,member.plugin_id,member.plugin_version,manifest.fingerprint)
            projected=factory.dispatcher.capability_projections(context.principal,context.workspace_scope)
            projection=next((p for p in projected if p.descriptor.capability_id==member.capability_id),None)
            if projection is not None and (not ceiling or member.capability_id in ceiling):
                descriptors[member.capability_id]=member.plugin_fingerprint
        deadline=None if not task['deadline'] else datetime.fromisoformat(task['deadline'].replace('Z','+00:00'))
        if deadline is not None and deadline<=now:raise CatalogContractError('original task deadline expired')
        if task['goal_id']:
            goal=tx.execute('SELECT current_revision,state FROM persistent_goals WHERE deployment_id=? AND owner_scope=? AND goal_id=?',
                (self.store.deployment_id,owner_scope,task['goal_id'])).fetchone()
            if goal is None or goal['current_revision']!=task['goal_revision'] or goal['state'] in {'COMPLETED','CANCELLED','FAILED'}:
                raise CatalogContractError('original persistent goal revision unavailable')
        material={'owner_scope':owner_scope,'task_id':task_id,'task_revision':task['version'],'goal_revision':task['goal_revision'] or 0,
            'activation_epoch':task['activation_epoch'],'snapshot_hash':snapshot_hash,'principal_id':context.principal.principal_id,
            'capability_ceiling':sorted(descriptors),'permission_ceiling':sorted(context.principal.capabilities),
            'workspace_scope':context.workspace_scope,'task_ceiling':ceiling,'budget':budget,'deadline':task['deadline']}
        material['capability_ceiling_ref']='task-ceiling:'+canonical_sha256({'task_id':task_id,'owner_scope':owner_scope,'ceiling':ceiling})
        material['budget_snapshot_ref']='task-budget:'+canonical_sha256({'task_id':task_id,'owner_scope':owner_scope,'budget':budget})
        return material,deadline,snapshot.expires_at

    def projection_request(self,*,owner_scope,task_id,snapshot_hash):
        from contextlib import closing
        with self.store._write_lock,closing(self.store.connect()) as tx:
            tx.execute('BEGIN');material,_,_=self._material(tx,owner_scope,task_id,snapshot_hash)
        return {k:material[k] for k in ('task_revision','goal_revision','capability_ceiling_ref','budget_snapshot_ref')}

    def project_view(self,*,owner_scope,task_id,task_revision,goal_revision,snapshot_hash,
                     capability_ceiling_ref,budget_snapshot_ref,idempotency_key):
        import json
        from contextlib import closing
        from datetime import datetime,timezone,timedelta
        from src.domain.generic_capabilities.catalog import CapabilityViewV2,canonical_sha256
        if type(idempotency_key) is not str or not 1<=len(idempotency_key)<=200:
            raise CatalogContractError('bounded view idempotency key required')
        request={'owner_scope':owner_scope,'task_id':task_id,'task_revision':task_revision,'goal_revision':goal_revision,
            'snapshot_hash':snapshot_hash,'capability_ceiling_ref':capability_ceiling_ref,'budget_snapshot_ref':budget_snapshot_ref}
        request_hash=canonical_sha256(request)
        with self.store._write_lock,closing(self.store.connect()) as tx:
            tx.execute('BEGIN IMMEDIATE');material,deadline,snapshot_expiry=self._material(tx,owner_scope,task_id,snapshot_hash)
            if any(request[k]!=material[k] for k in request):raise CatalogContractError('original task projection CAS changed')
            prior=tx.execute("SELECT payload_json FROM domain_events WHERE stream_id=? AND event_type='generic.catalog_task_view_projected' AND json_extract(payload_json,'$.idempotency_key')=?",
                ('generic-view:'+owner_scope+':'+task_id,idempotency_key)).fetchone()
            now=datetime.now(timezone.utc)
            if prior:
                saved=json.loads(prior[0])
                if saved['request_hash']!=request_hash or saved['material']!=material:
                    raise CatalogContractError('view idempotency material changed')
                values=saved['view'];values['expires_at']=datetime.fromisoformat(values['expires_at'])
                values['capability_ceiling']=tuple(values['capability_ceiling']);values['permission_ceiling']=tuple(values['permission_ceiling'])
                view=CapabilityViewV2(**values)
                if view.expires_at<=now:raise CatalogContractError('projected view expired; request a new view')
                return view
            expiry=min(t for t in (now+timedelta(minutes=5),deadline,snapshot_expiry) if t is not None)
            import re
            workspace=material['workspace_scope']
            # The typed field is an identifier, while the original owner can
            # store a Windows path. Preserve its exact text in durable material
            # and use its content reference when it cannot be an identifier.
            workspace_ref=('workspace:none' if workspace is None else workspace if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}',workspace) else 'workspace:'+canonical_sha256(workspace))
            view=CapabilityViewV2.create(snapshot_hash=snapshot_hash,task_id=task_id,task_revision=task_revision,
                goal_revision=goal_revision,activation_epoch=material['activation_epoch'],owner_scope=owner_scope,
                workspace_scope=workspace_ref,capability_ceiling=tuple(material['capability_ceiling']),
                permission_ceiling=tuple(material['permission_ceiling']),budget_snapshot_ref=budget_snapshot_ref,expires_at=expiry)
            document=asdict(view);document['expires_at']=view.expires_at.isoformat()
            self.store._append_event(tx,'generic-view:'+owner_scope+':'+task_id,'generic.catalog_task_view_projected',material['principal_id'],
                {'idempotency_key':idempotency_key,'request_hash':request_hash,'material':material,'view':document},correlation_id=task_id)
            tx.commit();return view


def compare_native_snapshots(catalog, *, owner_scope, snapshot_id, other_snapshot_id):
    left=catalog.read_snapshot(owner_scope=owner_scope,snapshot_id=snapshot_id)
    right=catalog.read_snapshot(owner_scope=owner_scope,snapshot_id=other_snapshot_id)
    if left is None or right is None:
        raise CatalogContractError('Both snapshots must belong to this original catalog owner')
    def manifests(snapshot):
        values={}
        for member in snapshot.members:
            key=(member.plugin_id,member.plugin_version)
            if key not in values:
                values[key]=catalog.read_manifest_at(owner_scope=owner_scope,plugin_id=key[0],plugin_version=key[1],fingerprint=member.plugin_fingerprint)
                if values[key] is None:raise CatalogContractError('Snapshot immutable manifest is unavailable')
            manifest=values[key]
            declaration=next((c for c in manifest.capabilities if c.capability_id==member.capability_id
                and c.capability_version==member.capability_version),None)
            if (manifest.fingerprint.fingerprint!=member.plugin_fingerprint
                    or manifest.manifest_hash!=member.manifest_hash or declaration is None
                    or declaration.input_schema.canonical_sha256!=member.input_schema_hash
                    or declaration.output_schema.canonical_sha256!=member.output_schema_hash
                    or declaration.parameter_schema.canonical_sha256!=member.parameter_schema_hash
                    or manifest.configuration_fingerprint!=member.configuration_fingerprint):
                raise CatalogContractError('Snapshot member differs from its immutable manifest')
        return values
    old,new=manifests(left),manifests(right)
    comparisons=[]
    for old_key,old_manifest in sorted(old.items()):
        for new_key,new_manifest in sorted(new.items()):
            if old_key[0]==new_key[0]:
                comparisons.append({'plugin_id':old_key[0],'old_version':old_key[1],'new_version':new_key[1],
                    'decision':asdict(CatalogContractService.compare_manifests(old_manifest,new_manifest))})
    return {'snapshot_id':snapshot_id,'other_snapshot_id':other_snapshot_id,
        'old_snapshot_hash':left.snapshot_hash,'new_snapshot_hash':right.snapshot_hash,
        'added':[{'plugin_id':p,'plugin_version':v} for p,v in sorted(new.keys()-old.keys())],
        'removed':[{'plugin_id':p,'plugin_version':v} for p,v in sorted(old.keys()-new.keys())],
        'compatibility':comparisons}

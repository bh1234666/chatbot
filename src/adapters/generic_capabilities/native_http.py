"""Production Generic lifecycle projection over original tool/Runtime owners.

Catalog metadata is persisted as original Store domain events. Mutations use
NativeCapabilityLifecycle; work is admitted by Runtime, never executed here.
"""
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
from backend.domain import DomainFault, utc_now
from backend.generic_capability_lifecycle import NativeCapabilityLifecycle, ALIAS_KEY
from backend.generic_provider_owner import KINDS


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()).hexdigest()


class NativeGenericLifecycleHttp:
    def __init__(self, runtime):
        self.runtime=runtime; self.store=runtime.store; self.dispatcher=runtime.dispatcher
        self.lifecycle=NativeCapabilityLifecycle(self.dispatcher)
        from backend.native_plugin_catalog import NativePluginCatalog, NativeCalculatorPluginFactory
        self.plugin_factory = NativeCalculatorPluginFactory(self.dispatcher, runtime)
        self.plugin_catalog = NativePluginCatalog(self.store, [self.plugin_factory])
        self.plugin_catalog.initialize()
        self._external_factory_lock=__import__('threading').RLock()
        self.dispatcher.generic_plugin_catalog = self.plugin_catalog

    def _external_manifests(self,principal,unavailable=None):
        from backend.native_external_factory import NativeExternalPluginFactory
        from backend.native_external_secrets import capture_secret_pins
        from backend.generic_provider_owner import KINDS
        from src.domain.generic_capabilities.catalog import canonical_sha256,CatalogContractError
        if getattr(self.dispatcher,'external',None) is None:return []
        with self._external_factory_lock,closing(self.store.connect()) as tx:
            endpoints=tx.execute("SELECT endpoint_id,kind,version,configuration_json,address FROM endpoints WHERE status='PUBLISHED' AND launch_mode!='disabled' AND owner_scope IN (?,?) ORDER BY endpoint_id",(principal.owner_scope,'deployment/'+self.store.deployment_id)).fetchall()
            manifests=[]
            for endpoint in endpoints:
                for capability,kinds in KINDS.items():
                    if endpoint['kind'] not in kinds:continue
                    enabled=tx.execute("SELECT 1 FROM tool_registry WHERE tool_id=? AND status='ENABLED'",(capability,)).fetchone()
                    if enabled is None:continue
                    try:secret_hash=canonical_sha256(capture_secret_pins(self.store,endpoint))
                    except CatalogContractError as exc:
                        if unavailable is not None:unavailable.append({'endpoint_id':endpoint['endpoint_id'],'capability_id':capability,'state':'UNAVAILABLE','reason':str(exc)})
                        continue
                    binding=canonical_sha256({'scope':principal.owner_scope,'capability':capability,'endpoint_id':endpoint['endpoint_id'],
                        'version':endpoint['version'],'configuration_hash':digest(json.loads(endpoint['configuration_json'])),'address_hash':digest(endpoint['address']),
                        'secret_reference_set_hash':secret_hash})[:20]
                    key=('native.external.'+capability+'.'+binding,'1.0.0')
                    factory=self.plugin_catalog.factories.get(key)
                    if factory is None:
                        factory=NativeExternalPluginFactory(self.dispatcher,self.runtime,principal,capability,endpoint['endpoint_id'])
                        self.plugin_catalog.factories[(factory.factory_id,factory.factory_version)]=factory
                    manifests.append(asdict(factory.create_manifest('native.'+capability+'.'+binding,'1.0.0')))
            return manifests

    def authorize_management(self, principal):
        # Replayed HTTP receipts must still respect current management authority.
        with closing(self.store.connect()) as tx:
            row=tx.execute('SELECT owner_scope,status,capabilities_json FROM principals WHERE principal_id=?',
                (principal.principal_id,)).fetchone()
        if (row is None or row['status']!='ACTIVE' or row['owner_scope']!=principal.owner_scope
                or 'system.operator' not in json.loads(row['capabilities_json'])):
            raise DomainFault(403,'FORBIDDEN','authorization','Current catalog management authority is required')

    def _record(self, principal, kind, value):
        payload={**value,'owner_scope':principal.owner_scope,'principal_id':principal.principal_id}
        with self.store._write_lock, closing(self.store.connect()) as tx:
            tx.execute('BEGIN IMMEDIATE')
            event_id=self.store._append_event(tx,'generic-http:'+principal.owner_scope,kind,
                principal.principal_id,payload)
            tx.commit()
        return event_id

    def _event(self, principal, event_id, kind):
        with closing(self.store.connect()) as tx:
            row=tx.execute('SELECT event_id,payload_json,occurred_at FROM domain_events WHERE event_id=? AND event_type=? AND actor_id=?',(event_id,kind,principal.principal_id)).fetchone()
        if row is None:
            raise DomainFault(404,'NOT_FOUND','not_found','Scoped lifecycle record was not found')
        value=json.loads(row['payload_json'])
        if value.get('owner_scope')!=principal.owner_scope:
            raise DomainFault(404,'NOT_FOUND','not_found','Scoped lifecycle record was not found')
        return value

    def _catalog(self, principal):
        with closing(self.store.connect()) as tx:
            rows=tx.execute('SELECT * FROM tool_registry ORDER BY tool_id').fetchall()
        visible={x['function']['name'] for x in self.dispatcher.schemas(principal)}
        values=[]
        for row in rows:
            schema=json.loads(row['schema_json']); alias=schema.get(ALIAS_KEY)
            if alias and alias.get('owner_scope')!=principal.owner_scope: continue
            if not principal.is_operator and row['tool_id'] not in visible: continue
            values.append({'plugin_id':row['tool_id'],'plugin_version':str(row['version']),
                'state':row['status'],'factory_id':alias['producer_id'] if alias else row['tool_id'],
                'builtin':not bool(alias),'schema':schema['function']['parameters'],
                'schema_hash':digest(schema['function']['parameters']),
                'provider':alias.get('provider') if alias else None})
        return values

    def plugin(self, principal, plugin_id, version=None):
        found=next((x for x in self._catalog(principal) if x['plugin_id']==plugin_id),None)
        if found is None: raise DomainFault(404,'NOT_FOUND','not_found','Plugin was not found')
        if version is not None and str(version)!=found['plugin_version']:
            raise DomainFault(409,'VERSION_CONFLICT','conflict','Plugin version is not current')
        return found

    def _typed_management_receipt(self, principal, request_id, result):
        # Use the existing owner transaction's committed lifecycle event as the receipt.
        with closing(self.store.connect()) as tx:
            row=tx.execute("SELECT event_id FROM domain_events WHERE actor_id=? AND correlation_id=? "
                "AND event_type='generic.plugin_lifecycle_changed' "
                "AND json_extract(payload_json,'$.owner_scope')=? ORDER BY occurred_at DESC,rowid DESC LIMIT 1",
                (principal.principal_id,request_id,principal.owner_scope)).fetchone()
        if row is None:
            raise DomainFault(503,'DEPENDENCY_UNAVAILABLE','dependency','Committed lifecycle receipt is unavailable')
        return {**result,'operation_id':row['event_id']}

    def _read_management(self, principal, operation_id):
        with closing(self.store.connect()) as tx:
            row=tx.execute("SELECT event_type,payload_json FROM domain_events WHERE event_id=? AND actor_id=? "
                "AND event_type IN ('generic.management_completed','generic.plugin_lifecycle_changed','generic.catalog_published','generic.plugin_configuration_applied')",
                (operation_id,principal.principal_id)).fetchone()
        value=json.loads(row['payload_json']) if row else None
        if value is None or value.get('owner_scope')!=principal.owner_scope:
            raise DomainFault(404,'NOT_FOUND','not_found','Scoped management receipt was not found')
        if row['event_type']=='generic.management_completed':
            return {'operation_id':operation_id,**value}
        return {'operation_id':operation_id,'state':'COMPLETED','action':row['event_type'],'result':value}

    def _management(self, principal, action, result):
        if result.get('id'):
            plugin=self.plugin(principal,result['id'])
            self._record(principal,'generic.plugin_version_recorded',plugin)
        event=self._record(principal,'generic.management_completed',{'action':action,'result':result,'state':'COMPLETED'})
        return {'operation_id':event,'state':'COMPLETED','result':result}

    def read_plugin_version(self, principal, plugin_id, version):
        current=self.plugin(principal,plugin_id)
        if current['plugin_version']==str(version): return current
        with closing(self.store.connect()) as tx:
            row=tx.execute("SELECT payload_json FROM domain_events WHERE event_type='generic.plugin_version_recorded' "
                "AND json_extract(payload_json,'$.owner_scope')=? AND json_extract(payload_json,'$.plugin_id')=? "
                "AND json_extract(payload_json,'$.plugin_version')=? ORDER BY occurred_at DESC LIMIT 1",
                (principal.owner_scope,plugin_id,str(version))).fetchone()
        if row is None: raise DomainFault(404,'NOT_FOUND','not_found','Recorded plugin version was not found')
        return json.loads(row[0])

    def _snapshot(self, principal, snapshot_id):
        value=self._event(principal,snapshot_id,'generic.catalog_snapshot_published')
        if digest(value['members'])!=value['snapshot_hash']:
            raise DomainFault(409,'VERSION_CONFLICT','conflict','Snapshot integrity differs')
        return {'snapshot_id':snapshot_id,**value}

    def _validate(self, principal, body):
        from src.adapters.http.contract_middleware import validate_schema, HTTPContractViolation
        capability=body.get('capability_id')
        plugin=self.plugin(principal,capability,body.get('capability_version'))
        view={x['function']['name'] for x in self.dispatcher.schemas(principal)}
        if capability not in view or plugin['state']!='ENABLED':
            raise DomainFault(403,'FORBIDDEN','authorization','Capability is outside the effective tool view')
        arguments=body.get('arguments')
        if type(arguments) is not dict:
            raise DomainFault(422,'VALIDATION_ERROR','validation','arguments must be an object')
        try: validate_schema(arguments,plugin['schema'])
        except HTTPContractViolation as exc:
            raise DomainFault(422,'VALIDATION_ERROR','validation',exc.message) from None
        if body.get('input_schema_hash') not in (None,plugin['schema_hash']):
            raise DomainFault(409,'VERSION_CONFLICT','conflict','Schema changed')
        plugin_pin = None
        if any(key in body for key in ('plugin_id','plugin_version','plugin_fingerprint')):
            from backend.native_plugin_catalog import decode_manifest
            from src.domain.generic_capabilities.catalog import CatalogContractError
            if not all(key in body for key in ('plugin_id','plugin_version','plugin_fingerprint')):
                raise DomainFault(422,'VALIDATION_ERROR','validation','Complete plugin identity and fingerprint are required')
            typed = self.plugin_catalog.read_plugin(owner_scope=principal.owner_scope,
                plugin_id=body['plugin_id'],plugin_version=body['plugin_version'])
            if typed is None:
                raise DomainFault(404,'NOT_FOUND','not_found','Exact plugin version was not found')
            try:
                manifest = decode_manifest(typed['manifest'])
                if digest(asdict(manifest.fingerprint)) != digest(body['plugin_fingerprint']):
                    raise CatalogContractError('Supplied plugin fingerprint differs')
                declared = next((item for item in manifest.capabilities if item.capability_id==capability),None)
                if declared is None or declared.input_schema.canonical_sha256.lower()!=plugin['schema_hash'].lower():
                    raise CatalogContractError('Selected capability schema is outside this exact plugin')
                self.plugin_catalog.resolve_exact(owner_scope=principal.owner_scope,
                    plugin_id=manifest.plugin_id,plugin_version=manifest.plugin_version,fingerprint=manifest.fingerprint)
                plugin_pin={'plugin_id':manifest.plugin_id,'plugin_version':manifest.plugin_version,
                    'fingerprint':asdict(manifest.fingerprint)}
            except CatalogContractError as exc:
                raise DomainFault(409,'VERSION_CONFLICT','conflict',str(exc)) from None
        return {'capability_id':capability,'capability_version':plugin['plugin_version'],
            'input_schema_hash':plugin['schema_hash'],'arguments_hash':digest(arguments),
            'provider':plugin['provider'],'state':'VALIDATED',**({'plugin_pin':plugin_pin} if plugin_pin else {})}

    def _admission(self, principal, invocation_id):
        with closing(self.store.connect()) as tx:
            rows=tx.execute("SELECT payload_json FROM domain_events WHERE event_type='generic.runtime_invocation_admitted' AND actor_id=? AND correlation_id=? ORDER BY stream_seq LIMIT 1",(principal.principal_id,invocation_id)).fetchall()
        if not rows: raise DomainFault(404,'NOT_FOUND','not_found','Invocation was not admitted for this principal')
        value=json.loads(rows[0][0])
        if value['owner_scope']!=principal.owner_scope:
            raise DomainFault(404,'NOT_FOUND','not_found','Invocation was not found')
        return value

    def assert_dispatch(self, principal, handle_id, tool_call):
        """Narrow an admitted Generic request at the original dispatch boundary."""
        with closing(self.store.connect()) as tx:
            row=tx.execute('SELECT checkpoint_json FROM runtime_checkpoints WHERE handle_id=? AND owner_scope=?',
                           (handle_id,principal.owner_scope)).fetchone()
        binding=((json.loads(row[0]).get('body') or {}).get('_generic_lifecycle_request') if row else None)
        if not binding: return
        function=tool_call.get('function') or {}
        identity=self.dispatcher.resolve_tool_identity(str(function.get('name') or ''))
        if identity.get('canonical_tool_id')!=binding['capability_id']:
            raise DomainFault(403,'FORBIDDEN','authorization','This admitted request is restricted to its selected capability')
        plugin=self.plugin(principal,binding['capability_id'],binding['capability_version'])
        if plugin['schema_hash']!=binding['input_schema_hash'] or plugin['provider']!=binding['provider']:
            raise DomainFault(409,'VERSION_CONFLICT','conflict','Admitted capability schema or provider changed')
        raw=function.get('arguments') or '{}'
        arguments=json.loads(raw) if isinstance(raw,str) else raw
        original=binding['arguments']
        # Process admission can attach original server-issued grant/lease data.
        # These fields never authorize here; the process owner validates them.
        authority_keys={'approval_id','resource_grant_id','lease_id','fencing_token','target','cwd'}
        extras=set(arguments)-set(original)
        if extras and (plugin['factory_id']!='process.run' or not extras<=authority_keys):
            raise DomainFault(409,'VERSION_CONFLICT','conflict','Tool arguments differ from admitted request')
        if any(arguments.get(key)!=value for key,value in original.items()):
            raise DomainFault(409,'VERSION_CONFLICT','conflict','Tool arguments differ from admitted request')

    def _read_invocation(self, principal, invocation_id):
        admission=self._admission(principal,invocation_id)
        operation=self.store.operation(principal,invocation_id)
        with closing(self.store.connect()) as tx:
            row=tx.execute('SELECT conversation_id FROM operations WHERE handle_id=? AND owner_scope=?',
                           (invocation_id,principal.owner_scope)).fetchone()
        self._local_owner(principal).require_bound_conversation_account(principal,row['conversation_id'])
        facts=(operation.get('result') or {}).get('evidence') or []
        requested=admission['capability_id']
        fulfilled=any(x.get('status')=='ok' and requested in (x.get('canonical_tool_id'),x.get('wire_tool_id')) for x in facts)
        state='UNFULFILLED' if operation['status']=='completed' and not fulfilled else operation['status']
        from .control.native_composition import NativeCancellationComposition
        control=NativeCancellationComposition(self.runtime,principal)
        context=control.context(invocation_id)
        return {'invocation_id':invocation_id,'state':state,
            'requested_capability_observed':fulfilled,'admission':admission,'operation':operation,
            'receipt_ids':[digest(x) for x in facts],
            'cancellation_context':asdict(context) if context is not None else None,
            'control_readiness':control.readiness(invocation_id),
            'cancellation_scopes':control.repository.current_scopes(invocation_id)}

    def cancel_mutation_once(self, principal, route_key, request_id, command, operation):
        from .control.native_composition import cancellation_mutation_once
        return cancellation_mutation_once(self.store,principal,route_key,request_id,command,operation)

    def _local_owner(self, principal):
        resolver=getattr(self.runtime,'web_task_entry_resolver',None)
        owner=getattr(resolver(principal.owner_scope),'local',None) if callable(resolver) else None
        if owner is None:
            raise DomainFault(503,'DEPENDENCY_UNAVAILABLE','dependency','Original Local account admission owner is unavailable')
        return owner

    def handle(self, api_id, principal, path, body, request_id):
        unavailable_external_factories=[]
        external_manifests=self._external_manifests(principal,unavailable_external_factories)
        if api_id=='API-400': return {'plugins':self._catalog(principal),
            'typed_plugins':self.plugin_catalog.list_plugins(owner_scope=principal.owner_scope),
            'catalog_revision':self.plugin_catalog.catalog_revision(principal.owner_scope),
            'installed_manifests':[asdict(self.plugin_factory.create_manifest('native.calculator','1.0.0')),*external_manifests],
            'external_configuration_candidates':[
                {'factory_id':manifest['factory_id'],'factory_version':manifest['factory_version'],
                 'capability_id':manifest['capabilities'][0]['capability_id'],
                 'endpoint_pin':{key:self.plugin_catalog.factories[(manifest['factory_id'],manifest['factory_version'])].configuration[key]
                     for key in ('endpoint_id','endpoint_version','configuration_hash','address_hash','secret_reference_set_hash')}}
                for manifest in external_manifests],
            'unavailable_external_factories':unavailable_external_factories}
        if api_id=='API-401' and 'manifest' in body:
            from backend.native_plugin_catalog import decode_manifest, lifecycle_document
            from src.domain.generic_capabilities.catalog import CatalogContractError
            self.lifecycle._operator(principal)
            try:
                record=self.plugin_catalog.register(owner_scope=principal.owner_scope,
                    principal_ref=principal.principal_id, authority_ref='principal:'+principal.principal_id,
                    idempotency_key=request_id, expected_catalog_revision=body['expected_catalog_revision'],
                    manifest=decode_manifest(body['manifest']), correlation_id=request_id)
                return self._typed_management_receipt(principal,request_id,{'lifecycle':lifecycle_document(record)})
            except CatalogContractError as exc:
                raise DomainFault(422,'VALIDATION_ERROR','validation',str(exc)) from None
        if api_id in ('API-402','API-403'):
            typed=self.plugin_catalog.read_plugin(owner_scope=principal.owner_scope,
                plugin_id=path['plugin_id'],plugin_version=path['plugin_version'])
            if typed is not None:
                if api_id=='API-402':return typed
                from backend.native_plugin_catalog import decode_lifecycle, lifecycle_document
                from src.domain.generic_capabilities.catalog import CatalogContractError, PluginLifecycleState
                self.lifecycle._operator(principal)
                if body.get('expected_revision')!=typed['lifecycle']['revision']:
                    raise DomainFault(409,'VERSION_CONFLICT','conflict','Plugin lifecycle revision changed')
                try:
                    record=self.plugin_catalog.transition(current=decode_lifecycle(typed['lifecycle']),
                        target=PluginLifecycleState(body['target_state']),expected_revision=body['expected_revision'],
                        principal_ref=principal.principal_id,authority_ref='principal:'+principal.principal_id,
                        idempotency_key=request_id,reason_code='operator_transition',
                        occurred_at=datetime.now(timezone.utc),correlation_id=request_id)
                    return self._typed_management_receipt(principal,request_id,{'lifecycle':lifecycle_document(record)})
                except (CatalogContractError,ValueError) as exc:
                    raise DomainFault(422,'VALIDATION_ERROR','validation',str(exc)) from None
        if api_id=='API-401':
            return self._management(principal,'register',self.lifecycle.register(principal,body))
        if api_id=='API-402': return self.read_plugin_version(principal,path['plugin_id'],path['plugin_version'])
        if api_id=='API-403':
            self.lifecycle._operator(principal)
            plugin=self.plugin(principal,path['plugin_id'],path['plugin_version'])
            expected=body.get('expected_version')
            if expected!=int(plugin['plugin_version']): raise DomainFault(409,'VERSION_CONFLICT','conflict','Plugin version changed')
            target=body.get('target_state')
            if target not in ('ENABLED','DISABLED'):
                raise DomainFault(422,'VALIDATION_ERROR','validation','Native lifecycle supports ENABLED or DISABLED')
            if target=='ENABLED' and plugin['factory_id'] in KINDS and not plugin['provider'] and not plugin['builtin']:
                raise DomainFault(409,'VERSION_CONFLICT','configuration','Bind a published provider first')
            self._record(principal,'generic.plugin_version_recorded',plugin)
            result=self.dispatcher.mutate_tool(principal,path['plugin_id'],{'expected_version':expected,'action':'enable' if target=='ENABLED' else 'disable'})
            return self._management(principal,'transition',result)
        if api_id=='API-404':
            typed=self.plugin_catalog.read_snapshot(owner_scope=principal.owner_scope,snapshot_id=path['snapshot_id'])
            return self.plugin_catalog._snapshot_document(typed) if typed is not None else self._snapshot(principal,path['snapshot_id'])
        if api_id=='API-405':
            self.store.operation(principal,path['task_id'])
            typed_snapshot=self.plugin_catalog.read_snapshot(owner_scope=principal.owner_scope,snapshot_id=body['snapshot_id'])
            if typed_snapshot is not None:
                from backend.native_catalog_views import NativeCatalogTaskViews
                from src.domain.generic_capabilities.catalog import CatalogContractError
                projection=NativeCatalogTaskViews(self.plugin_catalog)
                try:
                    context=self.store.operation_execution_context(principal.owner_scope,path['task_id'])
                    if context is None or context.principal is None or context.principal.principal_id!=principal.principal_id:
                        raise CatalogContractError('View reader differs from original task principal')
                    expected=projection.projection_request(owner_scope=principal.owner_scope,task_id=path['task_id'],snapshot_hash=typed_snapshot.snapshot_hash)
                    view=projection.project_view(owner_scope=principal.owner_scope,task_id=path['task_id'],snapshot_hash=typed_snapshot.snapshot_hash,idempotency_key=request_id,**expected)
                    result=asdict(view);result['expires_at']=view.expires_at.isoformat()
                    return {**result,'execution_authority_issued':False}
                except CatalogContractError as exc:
                    raise DomainFault(409,'VERSION_CONFLICT','conflict',str(exc)) from None
            snapshot=self._snapshot(principal,body['snapshot_id'])
            current=self._catalog(principal)
            if digest(current)!=snapshot['snapshot_hash']: raise DomainFault(409,'VERSION_CONFLICT','conflict','Published snapshot is stale')
            allowed={x['function']['name'] for x in self.dispatcher.schemas(principal)}
            return {'task_id':path['task_id'],'snapshot_hash':snapshot['snapshot_hash'],
                    'capabilities':[x for x in current if x['plugin_id'] in allowed],
                    'execution_authority_issued':False}
        if api_id in ('API-406','API-407'):
            validated=self._validate(principal,body)
            if api_id=='API-407': validated.update(state='ADMISSIBLE',execution_authority_issued=False,
                authority_owner='Original Runtime/ToolDispatcher at execution; process grants remain separate')
            return validated
        if api_id=='API-408':
            validated=self._validate(principal,body)
            message='Execute the requested capability using its original tool and return the actual result. Requested capability and arguments: '+json.dumps({'capability_id':body['capability_id'],'arguments':body['arguments']},ensure_ascii=False)
            admission_body={'message':message,'client_message_id':'generic:'+request_id,
                'channel':'web-local-agent','agent_mode':'TASK'}
            admission_body['_generic_lifecycle_request']={**validated,'arguments':body['arguments']}
            for key in ('conversation_id','project_id','workspace_scope'):
                if body.get(key): admission_body[key]=body[key]
            operation,duplicate=self._local_owner(principal).submit_selected_conversation(principal,admission_body)
            handle=operation['handle_id']
            with self.store._write_lock,closing(self.store.connect()) as tx:
                tx.execute('BEGIN IMMEDIATE')
                self.store._append_event(tx,'chain:'+handle,'generic.runtime_invocation_admitted',principal.principal_id,
                    {**validated,'owner_scope':principal.owner_scope,'request_id':request_id,'execution_model':'original_runtime_task'},correlation_id=handle)
                tx.commit()
            return {'invocation_id':handle,'state':operation['status'],'requested_capability_observed':False,'duplicate':duplicate}
        if api_id in ('API-409','API-410','API-411','API-412','API-413'):
            invocation_id=path['invocation_id']; view=self._read_invocation(principal,invocation_id)
            if api_id=='API-409': return view
            if api_id=='API-410': return {**view,'events':self.store.operation_events(principal,invocation_id,0,64)}
            if api_id=='API-411':
                facts=(view['operation'].get('result') or {}).get('evidence') or []
                receipt=next((x for x in facts if digest(x)==path['receipt_id']),None)
                if receipt is None: raise DomainFault(404,'NOT_FOUND','not_found','Receipt was not found')
                return {'invocation_id':invocation_id,'receipt_id':path['receipt_id'],'receipt':receipt}
            if api_id=='API-412':
                from .control.native_composition import NativeCancellationComposition
                return NativeCancellationComposition(self.runtime,principal).cancel(invocation_id,body,request_id)
            return {'invocation_id':invocation_id,'error':view['operation'].get('error'),
                    'tool_errors':[x for x in (view['operation'].get('result') or {}).get('evidence',[]) if x.get('status') not in ('ok','skipped')]}
        if api_id=='API-414':
            typed=self.plugin_catalog.read_snapshot(owner_scope=principal.owner_scope,snapshot_id=path['snapshot_id'])
            other=self.plugin_catalog.read_snapshot(owner_scope=principal.owner_scope,snapshot_id=path['other_snapshot_id'])
            if typed is not None or other is not None:
                from backend.native_catalog_views import compare_native_snapshots
                from src.domain.generic_capabilities.catalog import CatalogContractError
                try:
                    return compare_native_snapshots(self.plugin_catalog,owner_scope=principal.owner_scope,
                        snapshot_id=path['snapshot_id'],other_snapshot_id=path['other_snapshot_id'])
                except CatalogContractError as exc:
                    raise DomainFault(409,'VERSION_CONFLICT','conflict',str(exc)) from None
            a=self._snapshot(principal,path['snapshot_id']); b=self._snapshot(principal,path['other_snapshot_id'])
            left={x['plugin_id']:x for x in a['members']}; right={x['plugin_id']:x for x in b['members']}
            return {'added':sorted(right.keys()-left.keys()),'removed':sorted(left.keys()-right.keys()),
                'changed':sorted(k for k in left.keys()&right.keys() if left[k]!=right[k])}
        if api_id=='API-415':
            if 'configuration' in body:
                from backend.native_catalog_configuration import NativeCatalogConfiguration
                from src.domain.generic_capabilities.catalog import CatalogContractError
                self.authorize_management(principal)
                owner=NativeCatalogConfiguration(self.plugin_catalog)
                identity={'owner_scope':principal.owner_scope,'plugin_id':path['plugin_id'],'plugin_version':path['plugin_version'],
                    'principal_ref':principal.principal_id,'authority_ref':'principal:'+principal.principal_id,'correlation_id':request_id}
                try:
                    staged=owner.stage(**identity,configuration=body['configuration'])
                    return owner.configure(**identity,**staged,operation='REPLACE',expected_lifecycle_revision=body['expected_lifecycle_revision'],idempotency_key=request_id)
                except CatalogContractError as exc:
                    raise DomainFault(409,'VERSION_CONFLICT','conflict',str(exc)) from None
            previous=self.plugin(principal,path['plugin_id'],path['plugin_version'])
            self._record(principal,'generic.plugin_version_recorded',previous)
            return self._management(principal,'configure',self.lifecycle.configure_provider(principal,path['plugin_id'],body))
        if api_id=='API-416' and 'expected_catalog_revision' in body:
            from src.domain.generic_capabilities.catalog import CatalogContractError
            self.lifecycle._operator(principal)
            try:
                candidate=self.plugin_catalog.publication_candidate(owner_scope=principal.owner_scope)
                if candidate['catalog_revision']!=body['expected_catalog_revision']:
                    raise DomainFault(409,'VERSION_CONFLICT','conflict','Publication catalog revision changed')
                if body.get('member_set_hash') not in (None,candidate['member_set_hash']):
                    raise DomainFault(409,'VERSION_CONFLICT','conflict','Publication member set changed')
                drain=self.plugin_catalog.observe_drain(owner_scope=principal.owner_scope,
                    principal_ref=principal.principal_id,authority_ref='principal:'+principal.principal_id,
                    correlation_id=request_id)
                snapshot=self.plugin_catalog.publish(owner_scope=principal.owner_scope,
                    expected_catalog_revision=body['expected_catalog_revision'],member_set_hash=candidate['member_set_hash'],
                    principal_ref=principal.principal_id,authority_ref='principal:'+principal.principal_id,
                    drain_decision_ref=drain,idempotency_key=request_id,correlation_id=request_id)
                return self.plugin_catalog._snapshot_document(snapshot)
            except CatalogContractError as exc:
                raise DomainFault(409,'VERSION_CONFLICT','conflict',str(exc)) from None
        if api_id=='API-416':
            self.lifecycle._operator(principal)
            members=self._catalog(principal); snapshot_hash=digest(members)
            if body.get('member_set_hash') not in (None,snapshot_hash): raise DomainFault(409,'VERSION_CONFLICT','conflict','Catalog members changed')
            event=self._record(principal,'generic.catalog_snapshot_published',{'members':members,'snapshot_hash':snapshot_hash,'published_at':utc_now()})
            return {'snapshot_id':event,'snapshot_hash':snapshot_hash,'member_count':len(members)}
        if api_id=='API-417':
            return self._read_management(principal,path['operation_id'])
        if api_id=='API-418':
            self._read_management(principal,path['operation_id'])
            raise DomainFault(409,'VERSION_CONFLICT','conflict','Synchronous original-owner management operation is already complete')
        raise DomainFault(404,'NOT_FOUND','not_found','Generic route was not found')

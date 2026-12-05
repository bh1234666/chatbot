"""Persistent F1 manifests and exact factories over the original Store owners.

This module owns catalog metadata only. Factory resolution does not issue task,
tool, process, budget or completion authority. Public input cannot import code.
"""
from contextlib import closing, nullcontext, ExitStack
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import inspect
import json
import re
from pathlib import Path

from src.domain.generic_capabilities.catalog import (
    CapabilityDeclaration, CapabilitySchema, CatalogContractError, GenericCapabilityKind,
    PluginFingerprint, PluginLifecycleRecord, PluginLifecycleState, PluginManifestV2,
    canonical_sha256, CapabilityCatalogSnapshotV2, CatalogSnapshotMember,
)
from src.application.generic_capabilities.catalog.service import CatalogContractService
from src.adapters.http.contract_middleware import validate_schema, HTTPContractViolation
from .generic_catalog_owner import CALCULATOR_RESULT_SCHEMA


def _json(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def _closed(value,keys,label):
    if type(value) is not dict or set(value)!=set(keys):
        raise CatalogContractError(label+' must contain exactly its declared fields')
    return value


def decode_manifest(document):
    """Reconstruct every nested value; never trust a caller's dataclass wrapper."""
    doc=json.loads(_json(document))
    _closed(doc,PluginManifestV2.__dataclass_fields__,'manifest')
    def semver(value):
        if type(value) is not str or re.fullmatch(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?',value) is None:
            raise CatalogContractError('version must be exact SemVer 2.0')
        pre=value.split('+',1)[0].partition('-')[2]
        if pre and any(part.isdigit() and len(part)>1 and part.startswith('0') for part in pre.split('.')):
            raise CatalogContractError('numeric prerelease identifiers cannot have leading zeros')
    for field in ('plugin_version','provider_version','factory_version'):semver(doc[field])
    if type(doc['capabilities']) is not list or not 1<=len(doc['capabilities'])<=256:
        raise CatalogContractError('manifest capability set must be bounded and nonempty')
    capabilities=[]
    for value in doc['capabilities']:
        _closed(value,CapabilityDeclaration.__dataclass_fields__,'capability')
        semver(value['capability_version'])
        for name in ('input_schema','output_schema','parameter_schema'):
            _closed(value[name],CapabilitySchema.__dataclass_fields__,name)
            semver(value[name]['semantic_version'])
            value[name]=CapabilitySchema(**value[name])
        if type(value['permission_requirements']) is not list:
            raise CatalogContractError('capability permissions must be an array')
        value['permission_requirements']=tuple(value['permission_requirements'])
        value['kind']=GenericCapabilityKind(value['kind'])
        capabilities.append(CapabilityDeclaration(**value))
    doc['capabilities']=tuple(capabilities)
    fp=doc['fingerprint'];_closed(fp,PluginFingerprint.__dataclass_fields__,'fingerprint')
    for key in ('schema_hashes','capability_identities'):
        if type(fp[key]) is not list:raise CatalogContractError(key+' must be an array')
        fp[key]=tuple(fp[key])
    doc['fingerprint']=PluginFingerprint(**fp)
    manifest=CatalogContractService.validate_manifest(PluginManifestV2(**doc))
    # Domain values check cross-pins; the persistence owner additionally proves
    # the manifest hash itself rather than accepting an arbitrary caller label.
    if canonical_sha256(manifest_material(manifest))!=manifest.manifest_hash:
        raise CatalogContractError('canonical manifest material differs from manifest_hash')
    return manifest


def manifest_material(manifest):
    value=asdict(manifest) if type(manifest) is PluginManifestV2 else dict(manifest)
    return {key:item for key,item in value.items() if key not in {'manifest_hash','fingerprint'}}


def lifecycle_document(record):
    result=asdict(record);result['state']=record.state.value
    result['occurred_at']=record.occurred_at.isoformat();return result


def decode_lifecycle(value):
    value=dict(value);value['state']=PluginLifecycleState(value['state'])
    value['occurred_at']=datetime.fromisoformat(value['occurred_at'])
    return PluginLifecycleRecord(**value)


class NativeCalculatorPluginFactory:
    """An explicitly composed factory for the actual original calculator owner."""
    factory_id='native.calculator.factory'
    factory_version='1.0.0'
    provider_id='backend.execution.ToolDispatcher.calculate'
    readiness_contract='original-runtime-claim-and-calculator-owner'

    def __init__(self,dispatcher,runtime=None):
        self.dispatcher=dispatcher;self.store=dispatcher.store;self.runtime=runtime
        from .generic_invocation_owner import NativeCalculatorInvocations
        from .generic_catalog_owner import NativeToolCatalogPins
        self._sources={}
        for cls in (type(dispatcher),NativeCalculatorInvocations,NativeToolCatalogPins,type(self)):
            source=Path(inspect.getsourcefile(cls)).resolve()
            self._sources[str(source)]=hashlib.sha256(source.read_bytes()).hexdigest().upper()
        self.package_hash=canonical_sha256(self._sources)
        with closing(self.store.connect()) as tx:
            row=tx.execute("SELECT version,status,schema_json FROM tool_registry WHERE tool_id='python.calculate'").fetchone()
        if row is None or row['status']!='ENABLED':raise CatalogContractError('original calculator is unavailable')
        self._tool_version=row['version'];self._schema_json=row['schema_json']
        self.provider_version=str(row['version'])+'.0.0'
        document=json.loads(row['schema_json'])['function']['parameters']
        empty={'type':'object','additionalProperties':False,'properties':{},'required':[]}
        self.configuration_schema=CapabilitySchema.create('native.calculator.configuration','1.0.0',
            {'type':'object','additionalProperties':False,'properties':{'max_expression_chars':{'type':'integer','minimum':1,'maximum':200}},'required':[]})
        self.configuration={}
        # The version mapping is explicit for this immutable native factory;
        # integer tool revision is not accepted as a manifest semantic version.
        schemas=(CapabilitySchema.create('python.calculate.input',self.provider_version,document),
            CapabilitySchema.create('python.calculate.output',self.provider_version,CALCULATOR_RESULT_SCHEMA),
            CapabilitySchema.create('python.calculate.parameters',self.provider_version,empty))
        hashes={key:canonical_sha256({'owner':self.provider_id,'contract':key,'package':self.package_hash})
            for key in ('contract','effect','security','authority','provenance','loss')}
        requirements=dispatcher._tool_permission_projection('python.calculate',None,set())[1]
        self.capabilities=(CapabilityDeclaration('python.calculate',self.provider_version,GenericCapabilityKind.QUERY,
            *schemas,requirements,*(hashes[k] for k in ('contract','effect','security','authority','provenance','loss'))),)

    def assert_current(self,connection):
        for source,expected in self._sources.items():
            if hashlib.sha256(Path(source).read_bytes()).hexdigest().upper()!=expected:
                raise CatalogContractError('factory package changed; restart and register an exact new version')
        row=connection.execute("SELECT version,status,schema_json FROM tool_registry WHERE tool_id='python.calculate'").fetchone()
        if row is None or row['status']!='ENABLED' or row['version']!=self._tool_version or row['schema_json']!=self._schema_json:
            raise CatalogContractError('original calculator schema/version/readiness changed')
        if not callable(getattr(getattr(self.dispatcher,'generic_invocations',None),'execute_calculator_invocation',None)):
            raise CatalogContractError('original calculator invocation owner is not composed')

    def create_manifest(self,plugin_id,plugin_version):
        values={'plugin_id':plugin_id,'plugin_version':plugin_version,'provider_id':self.provider_id,
            'provider_version':self.provider_version,'factory_id':self.factory_id,'factory_version':self.factory_version,
            'package_hash':self.package_hash,'configuration_schema_hash':self.configuration_schema.canonical_sha256,
            'configuration_fingerprint':canonical_sha256(self.configuration),'capabilities':self.capabilities,
            'readiness_contract':self.readiness_contract}
        material={**values,'capabilities':[asdict(c) for c in self.capabilities]}
        values['manifest_hash']=canonical_sha256(material)
        values['fingerprint']=PluginFingerprint.create(manifest_hash=values['manifest_hash'],package_hash=self.package_hash,
            factory_identity=self.factory_id,factory_version=self.factory_version,provider_identity=self.provider_id,
            provider_version=self.provider_version,schema_hashes=tuple(sorted({s.canonical_sha256 for c in self.capabilities
                for s in (c.input_schema,c.output_schema,c.parameter_schema)})),
            configuration_fingerprint=values['configuration_fingerprint'],capability_identities=tuple(sorted(c.identity for c in self.capabilities)))
        return decode_manifest(asdict(PluginManifestV2(**values)))

    def configured(self,configuration):
        import copy
        try:validate_schema(configuration,self.configuration_schema.document)
        except HTTPContractViolation as exc:raise CatalogContractError(exc.message) from None
        result=copy.copy(self);result.configuration=json.loads(_json(configuration));return result

    def validate_configured_arguments(self,arguments):
        if type(arguments) is not dict or type(arguments.get('expression')) is not str or len(arguments['expression'])>self.configuration.get('max_expression_chars',200):
            raise CatalogContractError('expression exceeds the exact configured calculator limit')

    def assert_drained(self,tx,owner_scope):
        if tx.execute("SELECT 1 FROM native_generic_invocations WHERE deployment_id=? AND owner_scope=? AND state!='SUCCEEDED' LIMIT 1",(self.store.deployment_id,owner_scope)).fetchone():
            raise CatalogContractError('original calculator invocation owner has unresolved work')

    def invoke(self,principal,task_id,tool_call,arguments,*,failure_counts):
        from . import runtime_ownership
        self.validate_configured_arguments(arguments)
        if self.runtime is None or type(failure_counts) is not dict:
            raise CatalogContractError('original Runtime and failure-count owner must be supplied')
        if runtime_ownership.current(self.store,task_id) is None:
            raise CatalogContractError('original Runtime claim required')
        if not self.dispatcher.generic_invocations.applicable(principal,task_id):
            raise CatalogContractError('original task and invocation owner must be applicable')
        function=tool_call.get('function') or {}
        if function.get('name')!='python.calculate' or json.loads(function.get('arguments') or '{}')!=arguments:
            raise CatalogContractError('factory invocation differs from original tool call')
        return self.runtime._execute_for_model(principal,task_id,tool_call,failure_counts)


class ResolvedNativePlugin:
    def __init__(self,catalog,owner_scope,manifest):
        self.catalog=catalog;self.owner_scope=owner_scope;self.manifest=manifest

    def invoke(self,principal,task_id,tool_call,arguments,*,failure_counts):
        if principal.owner_scope!=self.owner_scope:raise CatalogContractError('resolved plugin owner differs')
        # Re-resolve on every call. A previously returned Python object is not
        # durable execution authority after configuration or lifecycle changes.
        with self.catalog._gate(self.manifest):
            factory=self.catalog._resolve(self.owner_scope,self.manifest.plugin_id,
                self.manifest.plugin_version,self.manifest.fingerprint)
            return factory.invoke(principal,task_id,tool_call,arguments,failure_counts=failure_counts)


class NativePluginCatalog:
    """F1 registration/repository/factory ports, using original Store transactions."""
    def __init__(self,store,factories):
        self.store=store;self.factories={}
        for factory in factories:
            key=(factory.factory_id,factory.factory_version)
            if key in self.factories:raise CatalogContractError('duplicate exact factory binding')
            self.factories[key]=factory

    def _gate(self,manifest):
        factory=self.factories.get((manifest.factory_id,manifest.factory_version))
        return getattr(factory,'invocation_gate',self.store._write_lock)

    def _lifecycle_gate(self,current):
        stored=self.read_plugin(owner_scope=current.owner_scope,plugin_id=current.plugin_id,plugin_version=current.plugin_version)
        return self._gate(decode_manifest(stored['manifest'])) if stored else nullcontext()

    def _publication_gates(self):
        stack=ExitStack()
        for key,factory in sorted(self.factories.copy().items()):
            gate=getattr(factory,'invocation_gate',None)
            if gate is not None:stack.enter_context(gate)
        return stack

    def initialize(self):
        """Explicit composition migration, never implicit in read-only inspection."""
        with self.store._write_lock,closing(self.store.connect()) as tx:
            tx.executescript('''
            CREATE TABLE IF NOT EXISTS generic_capability_plugins(
              deployment_id TEXT NOT NULL,owner_scope TEXT NOT NULL,plugin_id TEXT NOT NULL,plugin_version TEXT NOT NULL,
              manifest_json TEXT NOT NULL,plugin_fingerprint TEXT NOT NULL,lifecycle_json TEXT NOT NULL,
              PRIMARY KEY(deployment_id,owner_scope,plugin_id,plugin_version));
            CREATE TABLE IF NOT EXISTS generic_plugin_configurations(
              deployment_id TEXT NOT NULL,owner_scope TEXT NOT NULL,plugin_id TEXT NOT NULL,plugin_version TEXT NOT NULL,
              schema_json TEXT NOT NULL,configuration_json TEXT NOT NULL,configuration_hash TEXT NOT NULL,
              PRIMARY KEY(deployment_id,owner_scope,plugin_id,plugin_version));
            CREATE TABLE IF NOT EXISTS generic_capability_management_idempotency(
              deployment_id TEXT NOT NULL,owner_scope TEXT NOT NULL,principal_ref TEXT NOT NULL,idempotency_key TEXT NOT NULL,
              request_hash TEXT NOT NULL,result_json TEXT NOT NULL,
              PRIMARY KEY(deployment_id,owner_scope,principal_ref,idempotency_key));
            CREATE TABLE IF NOT EXISTS generic_capability_snapshots(
              deployment_id TEXT NOT NULL,owner_scope TEXT NOT NULL,snapshot_id TEXT NOT NULL,
              snapshot_json TEXT NOT NULL,PRIMARY KEY(deployment_id,owner_scope,snapshot_id));
            ''');tx.commit()

    def _authority(self,tx,owner_scope,principal_ref,authority_ref):
        # authority_ref points at the original principal; it is not a new grant.
        if authority_ref!='principal:'+principal_ref:raise CatalogContractError('original principal authority reference required')
        row=tx.execute('SELECT owner_scope,status,capabilities_json FROM principals WHERE principal_id=?',(principal_ref,)).fetchone()
        capabilities=set(json.loads(row['capabilities_json'])) if row else set()
        if row is None or row['status']!='ACTIVE' or row['owner_scope']!=owner_scope or 'system.operator' not in capabilities:
            raise CatalogContractError('current original catalog manager authority unavailable')

    def _revision(self,tx,owner_scope):
        rows=tx.execute('SELECT plugin_id,plugin_version,plugin_fingerprint,lifecycle_json FROM generic_capability_plugins '
            'WHERE deployment_id=? AND owner_scope=? ORDER BY plugin_id,plugin_version',(self.store.deployment_id,owner_scope)).fetchall()
        return canonical_sha256([list(row) for row in rows])

    def catalog_revision(self,owner_scope):
        with closing(self.store.connect()) as tx:return self._revision(tx,owner_scope)

    def _factory(self,manifest,tx,owner_scope=None):
        factory=self.factories.get((manifest.factory_id,manifest.factory_version))
        if factory is None:raise CatalogContractError('exact factory is not composed')
        if hasattr(factory,'scope') and factory.scope!=owner_scope:raise CatalogContractError('factory owner scope differs')
        factory.assert_current(tx)
        config=tx.execute('SELECT configuration_json FROM generic_plugin_configurations WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=? AND configuration_hash=?',
            (self.store.deployment_id,owner_scope,manifest.plugin_id,manifest.plugin_version,manifest.configuration_fingerprint)).fetchone() if owner_scope is not None else None
        if config is not None:factory=factory.configured(json.loads(config['configuration_json']))
        expected=factory.create_manifest(manifest.plugin_id,manifest.plugin_version)
        if asdict(expected)!=asdict(manifest):raise CatalogContractError('manifest differs from actual bound factory/provider/package/configuration')
        return factory

    @staticmethod
    def validate_configuration(manifest,schema,configuration):
        if type(schema) is not CapabilitySchema or schema.canonical_sha256!=manifest.configuration_schema_hash:
            raise CatalogContractError('configuration schema/version pin differs')
        try:validate_schema(configuration,schema.document)
        except HTTPContractViolation as exc:raise CatalogContractError(exc.message) from None
        if canonical_sha256(configuration)!=manifest.configuration_fingerprint:
            raise CatalogContractError('configuration changed; register a new exact plugin version')

    def register(self,*,owner_scope,principal_ref,authority_ref,idempotency_key,
                 expected_catalog_revision,manifest,correlation_id):
        manifest=decode_manifest(asdict(manifest)) if type(manifest) is PluginManifestV2 else decode_manifest(manifest)
        if not all(type(v) is str and 1<=len(v)<=200 for v in (idempotency_key,correlation_id)):
            raise CatalogContractError('bounded request identity is required')
        request_hash=canonical_sha256({'action':'register','manifest':asdict(manifest),'expected_catalog_revision':expected_catalog_revision,
            'authority_ref':authority_ref,'correlation_id':correlation_id})
        with self.store._write_lock,closing(self.store.connect()) as tx:
            tx.execute('BEGIN IMMEDIATE');self._authority(tx,owner_scope,principal_ref,authority_ref)
            prior=tx.execute('SELECT request_hash,result_json FROM generic_capability_management_idempotency WHERE deployment_id=? '
                'AND owner_scope=? AND principal_ref=? AND idempotency_key=?',(self.store.deployment_id,owner_scope,principal_ref,idempotency_key)).fetchone()
            if prior:
                if prior['request_hash']!=request_hash:raise CatalogContractError('registration idempotency conflict')
                return decode_lifecycle(json.loads(prior['result_json']))
            if self._revision(tx,owner_scope)!=expected_catalog_revision:raise CatalogContractError('catalog revision changed')
            if tx.execute('SELECT 1 FROM generic_capability_plugins WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?',
                    (self.store.deployment_id,owner_scope,manifest.plugin_id,manifest.plugin_version)).fetchone():
                raise CatalogContractError('plugin semantic version is immutable and already registered')
            factory=self._factory(manifest,tx,owner_scope)
            self.validate_configuration(manifest,factory.configuration_schema,factory.configuration)
            now=datetime.now(timezone.utc)
            discovered=PluginLifecycleRecord(owner_scope,manifest.plugin_id,manifest.plugin_version,1,
                PluginLifecycleState.DISCOVERED,0,manifest.fingerprint.fingerprint,'manifest_registered',now)
            validated=discovered.transition(PluginLifecycleState.VALIDATED,expected_revision=1,reason_code='exact_factory_validated',occurred_at=now)
            key=(self.store.deployment_id,owner_scope,manifest.plugin_id,manifest.plugin_version)
            tx.execute('INSERT INTO generic_capability_plugins VALUES(?,?,?,?,?,?,?)',(*key,_json(asdict(manifest)),manifest.fingerprint.fingerprint,_json(lifecycle_document(validated))))
            tx.execute('INSERT INTO generic_plugin_configurations VALUES(?,?,?,?,?,?,?)',(*key,_json(asdict(factory.configuration_schema)),_json(factory.configuration),canonical_sha256(factory.configuration)))
            for record in (discovered,validated):
                self.store._append_event(tx,'generic-plugin:'+owner_scope+':'+manifest.plugin_id,'generic.plugin_lifecycle_changed',
                    principal_ref,lifecycle_document(record),correlation_id=correlation_id)
            tx.execute('INSERT INTO generic_capability_management_idempotency VALUES(?,?,?,?,?,?)',
                (self.store.deployment_id,owner_scope,principal_ref,idempotency_key,request_hash,_json(lifecycle_document(validated))))
            tx.commit();return validated

    def read_plugin(self,*,owner_scope,plugin_id,plugin_version):
        with closing(self.store.connect()) as tx:
            row=tx.execute('SELECT * FROM generic_capability_plugins WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?',
                (self.store.deployment_id,owner_scope,plugin_id,plugin_version)).fetchone()
        if row is None:return None
        manifest=decode_manifest(json.loads(row['manifest_json']));record=decode_lifecycle(json.loads(row['lifecycle_json']))
        if manifest.fingerprint.fingerprint!=row['plugin_fingerprint'] or record.plugin_fingerprint!=row['plugin_fingerprint']:
            raise CatalogContractError('durable manifest/lifecycle fingerprint differs')
        if (manifest.plugin_id,manifest.plugin_version)!=(plugin_id,plugin_version) or (record.owner_scope,record.plugin_id,record.plugin_version)!=(owner_scope,plugin_id,plugin_version):
            raise CatalogContractError('durable manifest/lifecycle identity differs')
        return {'manifest':asdict(manifest),'lifecycle':lifecycle_document(record)}

    def list_plugins(self,*,owner_scope):
        with closing(self.store.connect()) as tx:
            rows=tx.execute('SELECT plugin_id,plugin_version FROM generic_capability_plugins WHERE deployment_id=? AND owner_scope=? '
                'ORDER BY plugin_id,plugin_version',(self.store.deployment_id,owner_scope)).fetchall()
        return tuple(self.read_plugin(owner_scope=owner_scope,plugin_id=row['plugin_id'],plugin_version=row['plugin_version']) for row in rows)

    def _assert_persisted_external_drained(self,tx,manifest,owner_scope):
        """Retire an unavailable external binding through its original effect owner.

        This reads only the registration's immutable identity; it never composes
        a replacement factory or grants activation against a stale endpoint.
        """
        row=tx.execute('SELECT configuration_json,configuration_hash FROM generic_plugin_configurations WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?',
            (self.store.deployment_id,owner_scope,manifest.plugin_id,manifest.plugin_version)).fetchone()
        if row is None or len(manifest.capabilities)!=1:
            raise CatalogContractError('original factory drain owner required')
        configuration=json.loads(row['configuration_json'])
        fields={'endpoint_id','endpoint_version','configuration_hash','address_hash','secret_reference_set_hash'}
        if type(configuration) is not dict or set(configuration)!=fields:
            raise CatalogContractError('original external drain configuration differs')
        capability=manifest.capabilities[0].capability_id
        binding=canonical_sha256({'scope':owner_scope,'capability':capability,'endpoint_id':configuration['endpoint_id'],
            'version':configuration['endpoint_version'],'configuration_hash':configuration['configuration_hash'],
            'address_hash':configuration['address_hash'],'secret_reference_set_hash':configuration['secret_reference_set_hash']})[:20]
        if (manifest.factory_id!='native.external.'+capability+'.'+binding or manifest.factory_version!='1.0.0'
                or manifest.provider_id!='endpoint:'+configuration['endpoint_id']
                or manifest.provider_version!=str(configuration['endpoint_version'])+'.0.0'
                or canonical_sha256(configuration)!=row['configuration_hash']
                or row['configuration_hash']!=manifest.configuration_fingerprint):
            raise CatalogContractError('original external drain binding differs')
        if tx.execute("SELECT 1 FROM external_attempts WHERE owner_scope=? AND endpoint_id=? AND capability=? AND status NOT IN ('COMPLETED','FAILED') LIMIT 1",
                (owner_scope,configuration['endpoint_id'],capability)).fetchone():
            raise CatalogContractError('original external effect unresolved; lifecycle cannot settle UNKNOWN')

    def transition(self,*,current,target,expected_revision,principal_ref,authority_ref,idempotency_key,
                   reason_code,occurred_at,correlation_id):
        if not all(type(v) is str and 1<=len(v)<=200 for v in (idempotency_key,correlation_id)):
            raise CatalogContractError('bounded request identity is required')
        next_record=current.transition(target,expected_revision=expected_revision,reason_code=reason_code,occurred_at=occurred_at)
        request_hash=canonical_sha256({'action':'transition','current':lifecycle_document(current),'next':lifecycle_document(next_record),
            'authority_ref':authority_ref,'correlation_id':correlation_id})
        key=(self.store.deployment_id,current.owner_scope,current.plugin_id,current.plugin_version)
        with self._lifecycle_gate(current),self.store._write_lock,closing(self.store.connect()) as tx:
            tx.execute('BEGIN IMMEDIATE');self._authority(tx,current.owner_scope,principal_ref,authority_ref)
            prior=tx.execute('SELECT request_hash,result_json FROM generic_capability_management_idempotency WHERE deployment_id=? '
                'AND owner_scope=? AND principal_ref=? AND idempotency_key=?',(self.store.deployment_id,current.owner_scope,principal_ref,idempotency_key)).fetchone()
            if prior:
                if prior['request_hash']!=request_hash:raise CatalogContractError('transition idempotency conflict')
                return decode_lifecycle(json.loads(prior['result_json']))
            row=tx.execute('SELECT manifest_json,lifecycle_json,plugin_fingerprint FROM generic_capability_plugins WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?',key).fetchone()
            if row is None or decode_lifecycle(json.loads(row['lifecycle_json']))!=current:raise CatalogContractError('lifecycle CAS changed')
            manifest=decode_manifest(json.loads(row['manifest_json']))
            if (manifest.plugin_id,manifest.plugin_version)!=(current.plugin_id,current.plugin_version) or manifest.fingerprint.fingerprint!=row['plugin_fingerprint'] or current.plugin_fingerprint!=row['plugin_fingerprint']:
                raise CatalogContractError('durable lifecycle manifest identity differs')
            activating=target in {PluginLifecycleState.VALIDATED,PluginLifecycleState.ENABLED,PluginLifecycleState.READY}
            factory=self._factory(manifest,tx,current.owner_scope) if activating else self.factories.get((manifest.factory_id,manifest.factory_version))
            persisted_external=(factory is None and target in {PluginLifecycleState.DISABLED,PluginLifecycleState.RETIRED}
                and manifest.factory_id.startswith('native.external.'))
            if not persisted_external and (factory is None or not callable(getattr(factory,'assert_drained',None))):
                raise CatalogContractError('original factory drain owner required')
            if target is PluginLifecycleState.READY and factory.runtime is None:
                raise CatalogContractError('original Runtime is not composed')
            # The original calculator transaction and the exact invocation entry
            # share this Store RLock. Acquiring it waits for its committed result;
            # no generic RUNNING rows or second executor are introduced.
            if persisted_external:self._assert_persisted_external_drained(tx,manifest,current.owner_scope)
            else:factory.assert_drained(tx,current.owner_scope)
            if activating:
                config=tx.execute('SELECT schema_json,configuration_json,configuration_hash FROM generic_plugin_configurations WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?',key).fetchone()
                if config is None:raise CatalogContractError('exact configuration absent')
                schema=CapabilitySchema(**json.loads(config['schema_json']))
                self.validate_configuration(manifest,schema,json.loads(config['configuration_json']))
                if schema!=factory.configuration_schema or config['configuration_hash']!=manifest.configuration_fingerprint:
                    raise CatalogContractError('configuration version/identity differs')
            tx.execute('UPDATE generic_capability_plugins SET lifecycle_json=? WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?',(_json(lifecycle_document(next_record)),*key))
            self.store._append_event(tx,'generic-plugin:'+current.owner_scope+':'+current.plugin_id,'generic.plugin_drain_observed',principal_ref,
                {'owner_scope':current.owner_scope,'plugin_id':current.plugin_id,'plugin_version':current.plugin_version,
                 'revision':next_record.revision,'original_owner':'external_attempts' if persisted_external or hasattr(factory,'endpoint_id') else 'native_generic_invocations','pending':0,
                 'boundary':'original_factory_dispatch_return_and_effect_terminal'},correlation_id=correlation_id)
            self.store._append_event(tx,'generic-plugin:'+current.owner_scope+':'+current.plugin_id,'generic.plugin_lifecycle_changed',
                principal_ref,lifecycle_document(next_record),correlation_id=correlation_id)
            tx.execute('INSERT INTO generic_capability_management_idempotency VALUES(?,?,?,?,?,?)',
                (self.store.deployment_id,current.owner_scope,principal_ref,idempotency_key,request_hash,_json(lifecycle_document(next_record))))
            tx.commit();return next_record

    def _resolve(self,owner_scope,plugin_id,plugin_version,fingerprint):
        if type(fingerprint) is not PluginFingerprint:raise CatalogContractError('exact typed fingerprint required')
        with closing(self.store.connect()) as tx:
            tx.execute('BEGIN')
            key=(self.store.deployment_id,owner_scope,plugin_id,plugin_version)
            row=tx.execute('SELECT manifest_json,lifecycle_json,plugin_fingerprint FROM generic_capability_plugins WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?',key).fetchone()
            if row is None:raise CatalogContractError('exact owner-scoped plugin version absent')
            manifest=decode_manifest(json.loads(row['manifest_json']));lifecycle=decode_lifecycle(json.loads(row['lifecycle_json']))
            if (manifest.plugin_id,manifest.plugin_version)!=(plugin_id,plugin_version) or (lifecycle.owner_scope,lifecycle.plugin_id,lifecycle.plugin_version)!=(owner_scope,plugin_id,plugin_version) or row['plugin_fingerprint']!=manifest.fingerprint.fingerprint:
                raise CatalogContractError('durable exact factory identity differs')
            if lifecycle.state not in {PluginLifecycleState.ENABLED,PluginLifecycleState.READY} or lifecycle.plugin_fingerprint!=fingerprint.fingerprint or manifest.fingerprint!=fingerprint:
                raise CatalogContractError('exact fingerprint is not enabled')
            factory=self._factory(manifest,tx,owner_scope)
            config=tx.execute('SELECT schema_json,configuration_json,configuration_hash FROM generic_plugin_configurations WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?',key).fetchone()
            if config is None:raise CatalogContractError('exact configuration absent')
            schema=CapabilitySchema(**json.loads(config['schema_json']));value=json.loads(config['configuration_json'])
            self.validate_configuration(manifest,schema,value)
            if config['configuration_hash']!=manifest.configuration_fingerprint or schema!=factory.configuration_schema:
                raise CatalogContractError('configuration version/identity differs')
            return factory

    def resolve_exact(self,*,owner_scope,plugin_id,plugin_version,fingerprint):
        self._resolve(owner_scope,plugin_id,plugin_version,fingerprint)
        value=self.read_plugin(owner_scope=owner_scope,plugin_id=plugin_id,plugin_version=plugin_version)
        return ResolvedNativePlugin(self,owner_scope,decode_manifest(value['manifest']))

    def execute_calculator(self,principal,task_id,tool_call,arguments,*,plugin_id,plugin_version,fingerprint):
        """Dispatcher-only entry AFTER the original Runtime budget admission.

        The caller supplies the exact pin from its original durable checkpoint;
        this method never creates task/execution authority or calls Runtime again.
        """
        from . import runtime_ownership
        with self.store._write_lock:
            if type(fingerprint) is dict:
                registered=self.read_plugin(owner_scope=principal.owner_scope,plugin_id=plugin_id,plugin_version=plugin_version)
                if registered is None:raise CatalogContractError('exact owner-scoped plugin version absent')
                expected=decode_manifest(registered['manifest']).fingerprint
                if _json(fingerprint)!=_json(asdict(expected)):
                    raise CatalogContractError('complete factory fingerprint differs')
                fingerprint=expected
            factory=self._resolve(principal.owner_scope,plugin_id,plugin_version,fingerprint)
            factory.validate_configured_arguments(arguments)
            if runtime_ownership.current(self.store,task_id) is None or not factory.dispatcher.generic_invocations.applicable(principal,task_id):
                raise CatalogContractError('original Runtime task/invocation owner required')
            function=tool_call.get('function') or {}
            encoded=function.get('arguments') or '{}'
            original=json.loads(encoded) if isinstance(encoded,str) else encoded
            if function.get('name')!='python.calculate' or original!=arguments:
                raise CatalogContractError('exact factory call identity differs')
            return factory.dispatcher.generic_invocations.execute_calculator(principal,task_id,tool_call,arguments)

    def execute_external(self,principal,task_id,tool_call,arguments,*,plugin_id,plugin_version,fingerprint):
        stored=self.read_plugin(owner_scope=principal.owner_scope,plugin_id=plugin_id,plugin_version=plugin_version)
        if stored is None:raise CatalogContractError('external plugin absent')
        manifest=decode_manifest(stored['manifest'])
        if _json(asdict(fingerprint) if type(fingerprint) is PluginFingerprint else fingerprint)!=_json(asdict(manifest.fingerprint)):
            raise CatalogContractError('complete external factory fingerprint differs')
        with self._gate(manifest):
            factory=self._resolve(principal.owner_scope,plugin_id,plugin_version,manifest.fingerprint)
            if not hasattr(factory,'endpoint_id') or tool_call.get('function',{}).get('name')!=factory.capability:
                raise CatalogContractError('external factory capability differs')
            return factory.execute(principal,task_id,tool_call,arguments)

    def _members(self,tx,owner_scope):
        rows=tx.execute('SELECT manifest_json,lifecycle_json FROM generic_capability_plugins WHERE deployment_id=? AND owner_scope=? ORDER BY plugin_id,plugin_version',(self.store.deployment_id,owner_scope)).fetchall()
        members=[]
        for row in rows:
            lifecycle=decode_lifecycle(json.loads(row['lifecycle_json']))
            if lifecycle.state is not PluginLifecycleState.READY:continue
            manifest=decode_manifest(json.loads(row['manifest_json']))
            self._resolve(owner_scope,manifest.plugin_id,manifest.plugin_version,manifest.fingerprint)
            for capability in sorted(manifest.capabilities,key=lambda item:item.identity):
                members.append(CatalogSnapshotMember(len(members),manifest.plugin_id,manifest.plugin_version,
                    manifest.fingerprint.fingerprint,capability.capability_id,capability.capability_version,
                    manifest.manifest_hash,capability.input_schema.canonical_sha256,capability.output_schema.canonical_sha256,
                    capability.parameter_schema.canonical_sha256,manifest.configuration_fingerprint,lifecycle.revision))
        if not members:raise CatalogContractError('no READY catalog members')
        return tuple(members)

    def publication_candidate(self,*,owner_scope):
        with closing(self.store.connect()) as tx:
            tx.execute('BEGIN')
            members=self._members(tx,owner_scope)
            return {'catalog_revision':self._revision(tx,owner_scope),'member_set_hash':canonical_sha256([m.material() for m in members])}

    def observe_drain(self,*,owner_scope,principal_ref,authority_ref,correlation_id):
        # A receipt is an observation of the original commit boundary, not a
        # durable execution grant. publish rechecks it under the same boundary.
        with self._publication_gates(),self.store._write_lock,closing(self.store.connect()) as tx:
            tx.execute('BEGIN IMMEDIATE');self._authority(tx,owner_scope,principal_ref,authority_ref)
            members=self._members(tx,owner_scope)
            for member in members:
                manifest=self.read_manifest_at(owner_scope=owner_scope,plugin_id=member.plugin_id,plugin_version=member.plugin_version,fingerprint=member.plugin_fingerprint)
                self._factory(manifest,tx,owner_scope).assert_drained(tx,owner_scope)
            if tx.execute("SELECT 1 FROM native_generic_invocations WHERE deployment_id=? AND owner_scope=? AND state!='SUCCEEDED' LIMIT 1",(self.store.deployment_id,owner_scope)).fetchone():
                raise CatalogContractError('original invocation work is unresolved')
            payload={'owner_scope':owner_scope,'catalog_revision':self._revision(tx,owner_scope),
                'member_set_hash':canonical_sha256([m.material() for m in members]),'pending':0,
                'boundary':'original_factory_dispatch_return_and_effect_terminal'}
            event=self.store._append_event(tx,'generic-catalog:'+owner_scope,'generic.catalog_drain_observed',principal_ref,payload,correlation_id=correlation_id)
            tx.commit();return event

    @staticmethod
    def _snapshot_document(snapshot):
        value=asdict(snapshot)
        for name in ('created_at','expires_at','revoked_at'):
            value[name]=None if value[name] is None else value[name].isoformat()
        return value

    @staticmethod
    def _decode_snapshot(value):
        value=dict(value);value['members']=tuple(CatalogSnapshotMember(**m) for m in value['members'])
        for name in ('created_at','expires_at','revoked_at'):
            value[name]=None if value[name] is None else datetime.fromisoformat(value[name])
        return CapabilityCatalogSnapshotV2(**value)

    def publish(self,*,owner_scope,expected_catalog_revision,member_set_hash,principal_ref,authority_ref,
                drain_decision_ref,idempotency_key,correlation_id):
        if not all(type(v) is str and 1<=len(v)<=200 for v in (idempotency_key,correlation_id)):
            raise CatalogContractError('bounded request identity is required')
        request_hash=canonical_sha256({'action':'publish','revision':expected_catalog_revision,'members':member_set_hash,
            'drain':drain_decision_ref,'authority':authority_ref,'correlation_id':correlation_id})
        with self._publication_gates(),self.store._write_lock,closing(self.store.connect()) as tx:
            tx.execute('BEGIN IMMEDIATE');self._authority(tx,owner_scope,principal_ref,authority_ref)
            prior=tx.execute('SELECT request_hash,result_json FROM generic_capability_management_idempotency WHERE deployment_id=? AND owner_scope=? AND principal_ref=? AND idempotency_key=?',(self.store.deployment_id,owner_scope,principal_ref,idempotency_key)).fetchone()
            if prior:
                if prior['request_hash']!=request_hash:raise CatalogContractError('publication idempotency conflict')
                return self._decode_snapshot(json.loads(prior['result_json']))
            revision=self._revision(tx,owner_scope)
            members=self._members(tx,owner_scope)
            if revision!=expected_catalog_revision or canonical_sha256([m.material() for m in members])!=member_set_hash:
                raise CatalogContractError('publication catalog/member CAS changed')
            event=tx.execute("SELECT payload_json,actor_id FROM domain_events WHERE event_id=? AND event_type='generic.catalog_drain_observed'",(drain_decision_ref,)).fetchone()
            expected={'owner_scope':owner_scope,'catalog_revision':revision,'member_set_hash':member_set_hash,'pending':0,'boundary':'original_factory_dispatch_return_and_effect_terminal'}
            if event is None or event['actor_id']!=principal_ref or json.loads(event['payload_json'])!=expected:
                raise CatalogContractError('original drain receipt missing or stale')
            for member in members:
                manifest=self.read_manifest_at(owner_scope=owner_scope,plugin_id=member.plugin_id,plugin_version=member.plugin_version,fingerprint=member.plugin_fingerprint)
                self._factory(manifest,tx,owner_scope).assert_drained(tx,owner_scope)
            if tx.execute("SELECT 1 FROM native_generic_invocations WHERE deployment_id=? AND owner_scope=? AND state!='SUCCEEDED' LIMIT 1",(self.store.deployment_id,owner_scope)).fetchone():
                raise CatalogContractError('original invocation work is unresolved')
            snapshot=CapabilityCatalogSnapshotV2.create(owner_scope=owner_scope,snapshot_id='snapshot:'+canonical_sha256([owner_scope,request_hash])[:48],catalog_revision=revision,members=members,created_at=datetime.now(timezone.utc))
            document=_json(self._snapshot_document(snapshot))
            tx.execute('INSERT INTO generic_capability_snapshots VALUES(?,?,?,?)',(self.store.deployment_id,owner_scope,snapshot.snapshot_id,document))
            self.store._append_event(tx,'generic-catalog:'+owner_scope,'generic.catalog_published',principal_ref,
                {'owner_scope':owner_scope,'snapshot_id':snapshot.snapshot_id,'snapshot_hash':snapshot.snapshot_hash,'drain_decision_ref':drain_decision_ref},correlation_id=correlation_id)
            tx.execute('INSERT INTO generic_capability_management_idempotency VALUES(?,?,?,?,?,?)',(self.store.deployment_id,owner_scope,principal_ref,idempotency_key,request_hash,document))
            tx.commit();return snapshot

    def read_snapshot(self,*,owner_scope,snapshot_id):
        with closing(self.store.connect()) as tx:
            row=tx.execute('SELECT snapshot_json FROM generic_capability_snapshots WHERE deployment_id=? AND owner_scope=? AND snapshot_id=?',(self.store.deployment_id,owner_scope,snapshot_id)).fetchone()
        if row is None:return None
        snapshot=self._decode_snapshot(json.loads(row['snapshot_json']))
        if snapshot.owner_scope!=owner_scope or snapshot.snapshot_id!=snapshot_id:
            raise CatalogContractError('snapshot persisted identity differs')
        return snapshot

    def binding_state(self):
        return {'manifest_registration':True,'manifest_readback':True,'exact_factory_resolution':True,
            'synchronous_calculator_lifecycle':True,'snapshot_publication':True,
            'task_snapshot_views':True,
            'calculator_configuration_mutation':True,'external_configuration_mutation':True,'explicit_external_factory_drain':True,
            'full_f1_ready':False,'pending':['management_cancellation','external_secret_version_pins']}

    def project_view(self,**kwargs):
        from .native_catalog_views import NativeCatalogTaskViews
        return NativeCatalogTaskViews(self).project_view(**kwargs)

    def configure(self,**kwargs):
        from .native_catalog_configuration import NativeCatalogConfiguration
        return NativeCatalogConfiguration(self).configure(**kwargs)

    def read_manifest_at(self,*,owner_scope,plugin_id,plugin_version,fingerprint):
        current=self.read_plugin(owner_scope=owner_scope,plugin_id=plugin_id,plugin_version=plugin_version)
        if current is not None:
            manifest=decode_manifest(current['manifest'])
            if manifest.fingerprint.fingerprint==fingerprint:return manifest
        with closing(self.store.connect()) as tx:
            rows=tx.execute("SELECT payload_json FROM domain_events WHERE event_type='generic.plugin_configuration_applied' AND json_extract(payload_json,'$.owner_scope')=? AND json_extract(payload_json,'$.plugin_id')=? AND json_extract(payload_json,'$.plugin_version')=?",(owner_scope,plugin_id,plugin_version)).fetchall()
        for row in rows:
            value=json.loads(row[0])
            for field in ('prior_manifest','manifest'):
                candidate=decode_manifest(value[field])
                if candidate.plugin_id==plugin_id and candidate.plugin_version==plugin_version and candidate.fingerprint.fingerprint==fingerprint:return candidate
        return None

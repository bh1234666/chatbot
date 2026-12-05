"""Explicit external factories, using original endpoint/effect/artifact owners."""
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
import hashlib,inspect,json,threading
from src.domain.generic_capabilities.catalog import CapabilitySchema,CapabilityDeclaration,GenericCapabilityKind,CatalogContractError,canonical_sha256
from .native_plugin_catalog import NativeCalculatorPluginFactory
from .generic_provider_owner import NativeExternalProviderOwner,_material,KINDS
from .external import ExternalCapabilityService
from .native_external_secrets import capture_secret_pins,ExactExternalSecretControl


class NativeExternalPluginFactory:
    factory_version='1.0.0'
    create_manifest=NativeCalculatorPluginFactory.create_manifest
    def __init__(self,dispatcher,runtime,principal,capability,endpoint_id):
        self.dispatcher=dispatcher;self.runtime=runtime;self.store=dispatcher.store
        self.capability=capability;self.endpoint_id=endpoint_id
        self.provider_owner=NativeExternalProviderOwner(dispatcher.external)
        pin=self.provider_owner.capture(principal,capability,endpoint_id)
        with closing(self.store.connect()) as tx:
            bound_endpoint=tx.execute('SELECT * FROM endpoints WHERE endpoint_id=?',(endpoint_id,)).fetchone()
        self.secret_pins=capture_secret_pins(self.store,bound_endpoint)
        self.secret_reference_set_hash=canonical_sha256(self.secret_pins)
        self.scope=principal.owner_scope
        binding=canonical_sha256({'scope':principal.owner_scope,'capability':capability,'endpoint_id':endpoint_id,
            'version':pin['version'],'configuration_hash':pin['configuration_hash'],'address_hash':pin['address_hash'],
            'secret_reference_set_hash':self.secret_reference_set_hash})[:20]
        self.factory_id='native.external.'+capability+'.'+binding
        self.provider_id='endpoint:'+endpoint_id;self.provider_version=str(pin['version'])+'.0.0'
        self.readiness_contract='original-published-endpoint-and-runtime-effect-owner'
        self.invocation_gate=threading.RLock()
        self._sources={}
        for cls in (type(self),NativeExternalProviderOwner,ExternalCapabilityService,ExactExternalSecretControl,type(dispatcher)):
            path=Path(inspect.getsourcefile(cls)).resolve();self._sources[str(path)]=hashlib.sha256(path.read_bytes()).hexdigest().upper()
        self.package_hash=canonical_sha256(self._sources)
        with closing(self.store.connect()) as tx:
            endpoint=tx.execute('SELECT * FROM endpoints WHERE endpoint_id=?',(endpoint_id,)).fetchone()
            self.endpoint_material=_material(self.store,endpoint)
            row=tx.execute('SELECT * FROM tool_registry WHERE tool_id=?',(capability,)).fetchone()
        if row is None or row['status']!='ENABLED':raise CatalogContractError('original external tool unavailable')
        self._tool_version=row['version'];self._schema_json=row['schema_json']
        self.configuration={'endpoint_id':endpoint_id,'endpoint_version':pin['version'],'configuration_hash':pin['configuration_hash'],'address_hash':pin['address_hash'],'secret_reference_set_hash':self.secret_reference_set_hash}
        self.configuration_schema=CapabilitySchema.create('native.external.configuration','1.0.0',{
            'type':'object','additionalProperties':False,'properties':{
                'endpoint_id':{'type':'string'},'endpoint_version':{'type':'integer','minimum':1},
                'configuration_hash':{'type':'string'},'address_hash':{'type':'string'},'secret_reference_set_hash':{'type':'string'}},'required':list(self.configuration)})
        empty={'type':'object','additionalProperties':False,'properties':{},'required':[]}
        # External content/receipt payloads remain original provider contracts;
        # only their stable top-level native tool envelope is declared here.
        output={'type':'object','additionalProperties':False,'properties':{'status':{'type':'string'},'content':{'type':'object'},
            'receipts':{'type':'array','items':{'type':'object'}},'usage':{'type':'object'}},'required':['status','content','receipts']}
        version=str(row['version'])+'.0.0'
        schemas=(CapabilitySchema.create(capability+'.input',version,json.loads(row['schema_json'])['function']['parameters']),
            CapabilitySchema.create(capability+'.output',version,output),CapabilitySchema.create(capability+'.parameters',version,empty))
        permissions=dispatcher._tool_permission_projection(capability,principal,set(principal.capabilities))[1]
        facets={key:canonical_sha256({'owner':'ExternalCapabilityService','capability':capability,'facet':key,'package':self.package_hash}) for key in ('contract','effect','security','authority','provenance','loss')}
        self.capabilities=(CapabilityDeclaration(capability,version,GenericCapabilityKind.GENERATOR if capability=='speech.tts' else GenericCapabilityKind.ACTION,
            *schemas,permissions,*(facets[k] for k in ('contract','effect','security','authority','provenance','loss'))),)

    def configured(self,configuration):
        if configuration!=self.configuration:raise CatalogContractError('external configuration must be changed by original endpoint Control owner and repinned')
        return self

    def assert_current(self,tx):
        for source,expected in self._sources.items():
            if hashlib.sha256(Path(source).read_bytes()).hexdigest().upper()!=expected:raise CatalogContractError('external factory package changed')
        row=tx.execute('SELECT * FROM endpoints WHERE endpoint_id=?',(self.endpoint_id,)).fetchone()
        if row is None or _material(self.store,row)!=self.endpoint_material or row['status']!='PUBLISHED' or row['launch_mode']=='disabled':
            raise CatalogContractError('original endpoint pin changed')
        if capture_secret_pins(self.store,row)!=self.secret_pins:raise CatalogContractError('original endpoint secret version pin changed')
        tool=tx.execute('SELECT * FROM tool_registry WHERE tool_id=?',(self.capability,)).fetchone()
        if tool is None or tool['status']!='ENABLED' or tool['version']!=self._tool_version or tool['schema_json']!=self._schema_json:
            raise CatalogContractError('original external tool schema/version changed')

    def assert_drained(self,tx,owner_scope):
        rows=tx.execute("SELECT attempt_id,status FROM external_attempts WHERE owner_scope=? AND endpoint_id=? AND capability=? AND status NOT IN ('COMPLETED','FAILED')",
            (owner_scope,self.endpoint_id,self.capability)).fetchall()
        if rows:raise CatalogContractError('original external effect unresolved: '+','.join(row['status'] for row in rows))

    def execute(self,principal,task_id,tool_call,arguments):
        if principal.owner_scope!=self.scope:raise CatalogContractError('external factory owner scope differs')
        pin=self.provider_owner.capture(principal,self.capability,self.endpoint_id)
        if any(pin[k]!=v for k,v in self.configuration.items() if k not in {'endpoint_version','secret_reference_set_hash'}) or pin['version']!=self.configuration['endpoint_version']:
            raise CatalogContractError('external endpoint configuration differs')
        original=self.dispatcher.external
        view=object.__new__(type(original));view.__dict__.update(original.__dict__)
        view.control=ExactExternalSecretControl(original.control,principal,self.endpoint_material['owner_scope'],self.secret_pins,dispatcher=self.dispatcher,task_id=task_id,capability=self.capability)
        return NativeExternalProviderOwner(view).execute(principal,self.capability,arguments,task_id,provider_pin=pin)

    def invoke(self,principal,task_id,tool_call,arguments,*,failure_counts):
        from .generic_provider_owner import pinned_alias_provider
        function=tool_call.get('function') or {}
        if function.get('name')!=self.capability or json.loads(function.get('arguments') or '{}')!=arguments:
            raise CatalogContractError('external factory invocation differs from original tool call')
        pin=self.provider_owner.capture(principal,self.capability,self.endpoint_id)
        control=ExactExternalSecretControl(self.dispatcher.external.control,principal,self.endpoint_material['owner_scope'],self.secret_pins,
            dispatcher=self.dispatcher,task_id=task_id,capability=self.capability)
        with pinned_alias_provider(self.store,task_id,self.capability,pin,secret_control=control):
            return self.runtime._execute_for_model(principal,task_id,tool_call,failure_counts)

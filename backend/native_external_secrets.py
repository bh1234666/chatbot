"""Exact original Control secret bindings for one external invocation."""
from contextlib import closing
from dataclasses import replace
import hashlib,json,secrets
from src.domain.generic_capabilities.catalog import CatalogContractError,canonical_sha256
from src.adapters.generic_capabilities.execution.native_provider_ports import _purposes


def capture_secret_pins(store,endpoint):
    configuration=json.loads(endpoint['configuration_json'])
    with closing(store.connect()) as tx:
        pins=[]
        for purpose in _purposes(configuration):
            row=tx.execute('SELECT version,secret_ref,secret_hash FROM secret_status WHERE purpose=?',(purpose,)).fetchone()
            if row is None:raise CatalogContractError('configured external secret purpose has no original binding')
            reference=row['secret_ref']
            reference_type='ENVIRONMENT_REFERENCE' if reference.startswith('env:') else 'DPAPI_SECRET_REF' if reference.startswith('secret:') else None
            if reference_type is None:raise CatalogContractError('original secret reference type unsupported')
            pins.append({'purpose':purpose,'version':row['version'],'secret_ref':reference,'secret_hash':row['secret_hash'],'reference_type':reference_type})
    return tuple(pins)


class ExactExternalSecretControl:
    def __init__(self,control,principal,endpoint_owner_scope,pins,*,dispatcher,task_id,capability):
        self.original=control;self.principal=principal;self.endpoint_owner_scope=endpoint_owner_scope
        self.dispatcher=dispatcher;self.task_id=task_id;self.capability=capability
        self.pins={pin['purpose']:dict(pin) for pin in pins}

    def __getattr__(self,name):return getattr(self.original,name)

    def _assert(self,purpose):
        pin=self.pins.get(purpose)
        if pin is None:raise CatalogContractError('secret purpose is outside the exact endpoint binding')
        with closing(self.original.store.connect()) as tx:
            actor=tx.execute('SELECT owner_scope,principal_type,status,capabilities_json FROM principals WHERE principal_id=?',(self.principal.principal_id,)).fetchone()
            row=tx.execute('SELECT version,secret_ref,secret_hash FROM secret_status WHERE purpose=?',(purpose,)).fetchone()
        if (actor is None or actor['status']!='ACTIVE' or actor['owner_scope']!=self.principal.owner_scope
                or self.endpoint_owner_scope not in {self.principal.owner_scope,'deployment/'+self.original.store.deployment_id}
                or actor['principal_type']!=self.principal.principal_type):
            raise CatalogContractError('original scoped principal authority unavailable')
        effective=replace(self.principal,capabilities=tuple(c for c in self.principal.capabilities if c in json.loads(actor['capabilities_json'])))
        effective,_=self.dispatcher._operation_authority(effective,self.task_id)
        if not self.dispatcher._tool_permission_projection(self.capability,effective,set())[0]:
            raise CatalogContractError('original tool authority unavailable')
        if row is None or any(row[k]!=pin[k] for k in ('version','secret_ref','secret_hash')):
            raise CatalogContractError('original external secret version/reference changed')
        if pin['reference_type']=='ENVIRONMENT_REFERENCE' and not self.original.validate_environment_secret_ref(purpose,pin['secret_ref'],pin['version']):
            raise CatalogContractError('exact original environment secret unavailable or changed')
        return pin

    def resolve_secret(self,purpose):
        pin=self._assert(purpose)
        value=self.original.resolve_secret(purpose)
        try:
            self._assert(purpose)
            if not secrets.compare_digest(hashlib.sha256(value.encode('utf-8')).hexdigest(),pin['secret_hash']):
                raise CatalogContractError('resolved external secret material differs from exact binding')
            return value
        except BaseException:
            value=None
            raise

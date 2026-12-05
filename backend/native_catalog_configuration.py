"""Original catalog configuration commands; no execution or task queue."""
from contextlib import closing
from dataclasses import asdict,replace
from datetime import datetime,timezone
import json
from src.domain.generic_capabilities.catalog import CatalogContractError,PluginLifecycleState,canonical_sha256
from .native_plugin_catalog import decode_manifest,decode_lifecycle,lifecycle_document,_json


class NativeCatalogConfiguration:
    def __init__(self,catalog):self.catalog=catalog;self.store=catalog.store

    def stage(self,*,owner_scope,plugin_id,plugin_version,principal_ref,authority_ref,configuration,correlation_id):
        with self.store._write_lock,closing(self.store.connect()) as tx:
            tx.execute('BEGIN IMMEDIATE');self.catalog._authority(tx,owner_scope,principal_ref,authority_ref)
            row=tx.execute('SELECT manifest_json FROM generic_capability_plugins WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?',
                (self.store.deployment_id,owner_scope,plugin_id,plugin_version)).fetchone()
            if row is None:raise CatalogContractError('configuration plugin absent')
            manifest=decode_manifest(json.loads(row[0]))
            if manifest.factory_id.startswith('native.external.'):
                # A retry reads its original staging receipt even after endpoint
                # rotation/restart; configure still rechecks current authority.
                prior=tx.execute("SELECT event_id,payload_json FROM domain_events WHERE stream_id=? AND event_type='generic.plugin_configuration_staged' AND actor_id=? AND correlation_id=?",('generic-plugin:'+owner_scope+':'+plugin_id,principal_ref,correlation_id)).fetchone()
                if prior:
                    value=json.loads(prior['payload_json'])
                    if any(value.get(k)!=v for k,v in {'owner_scope':owner_scope,'plugin_id':plugin_id,'plugin_version':plugin_version,'configuration':configuration}.items()):
                        raise CatalogContractError('configuration staging idempotency conflict')
                    return {'configuration_ref':prior['event_id'],**{k:value[k] for k in ('configuration_hash','configuration_schema_hash','secret_reference_set_hash')}}
                from .native_external_configuration import replacement_factory,replacement_schema
                factory,_=replacement_factory(self.catalog,tx,owner_scope,manifest,configuration)
                staged_configuration=configuration
                secret_hash=factory.secret_reference_set_hash
                schema_hash=replacement_schema(factory).canonical_sha256
            else:
                factory=self.catalog._factory(manifest,tx,owner_scope)
                staged_configuration=factory.configured(configuration).configuration
                secret_hash=canonical_sha256([])
                schema_hash=factory.configuration_schema.canonical_sha256
            value={'owner_scope':owner_scope,'plugin_id':plugin_id,'plugin_version':plugin_version,
                'configuration':staged_configuration,'configuration_hash':canonical_sha256(staged_configuration),
                'configuration_schema_hash':schema_hash,
                'secret_reference_set_hash':secret_hash}
            prior=tx.execute("SELECT event_id,payload_json FROM domain_events WHERE stream_id=? AND event_type='generic.plugin_configuration_staged' AND actor_id=? AND correlation_id=?",('generic-plugin:'+owner_scope+':'+plugin_id,principal_ref,correlation_id)).fetchone()
            if prior:
                if json.loads(prior['payload_json'])!=value:raise CatalogContractError('configuration staging idempotency conflict')
                return {'configuration_ref':prior['event_id'],**{k:value[k] for k in ('configuration_hash','configuration_schema_hash','secret_reference_set_hash')}}
            event=self.store._append_event(tx,'generic-plugin:'+owner_scope+':'+plugin_id,'generic.plugin_configuration_staged',principal_ref,value,correlation_id=correlation_id)
            tx.commit();return {'configuration_ref':event,**{k:value[k] for k in ('configuration_hash','configuration_schema_hash','secret_reference_set_hash')}}

    def configure(self,*,owner_scope,plugin_id,plugin_version,operation,expected_lifecycle_revision,
                  configuration_schema_hash,configuration_ref,configuration_hash,secret_reference_set_hash,
                  principal_ref,authority_ref,idempotency_key,correlation_id):
        if operation!='REPLACE':raise CatalogContractError('configuration operation must be REPLACE')
        if not all(type(v) is str and 1<=len(v)<=200 for v in (idempotency_key,correlation_id)):
            raise CatalogContractError('bounded configuration identity required')
        request=locals().copy();request.pop('self');request_hash=canonical_sha256(request)
        stored=self.catalog.read_plugin(owner_scope=owner_scope,plugin_id=plugin_id,plugin_version=plugin_version)
        if stored and stored['manifest']['factory_id'].startswith('native.external.'):
            from .native_external_configuration import replace_external
            return replace_external(self,request)
        key=(self.store.deployment_id,owner_scope,plugin_id,plugin_version)
        with self.store._write_lock,closing(self.store.connect()) as tx:
            tx.execute('BEGIN IMMEDIATE');self.catalog._authority(tx,owner_scope,principal_ref,authority_ref)
            prior=tx.execute('SELECT request_hash,result_json FROM generic_capability_management_idempotency WHERE deployment_id=? AND owner_scope=? AND principal_ref=? AND idempotency_key=?',
                (self.store.deployment_id,owner_scope,principal_ref,idempotency_key)).fetchone()
            if prior:
                if prior['request_hash']!=request_hash:raise CatalogContractError('configuration idempotency conflict')
                return json.loads(prior['result_json'])
            row=tx.execute('SELECT manifest_json,lifecycle_json FROM generic_capability_plugins WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?',key).fetchone()
            if row is None:raise CatalogContractError('configuration plugin absent')
            manifest=decode_manifest(json.loads(row['manifest_json']));lifecycle=decode_lifecycle(json.loads(row['lifecycle_json']))
            if lifecycle.revision!=expected_lifecycle_revision or lifecycle.state is PluginLifecycleState.RETIRED:
                raise CatalogContractError('configuration lifecycle CAS changed or retired')
            event=tx.execute("SELECT actor_id,payload_json FROM domain_events WHERE event_id=? AND event_type='generic.plugin_configuration_staged'",(configuration_ref,)).fetchone()
            if event is None or event['actor_id']!=principal_ref:raise CatalogContractError('original configuration reference unavailable')
            staged=json.loads(event['payload_json'])
            expected={'owner_scope':owner_scope,'plugin_id':plugin_id,'plugin_version':plugin_version,
                'configuration_hash':configuration_hash,'configuration_schema_hash':configuration_schema_hash,'secret_reference_set_hash':secret_reference_set_hash}
            if any(staged.get(k)!=v for k,v in expected.items()) or secret_reference_set_hash!=canonical_sha256([]):
                raise CatalogContractError('configuration reference scope/hash/schema/secret set differs')
            factory=self.catalog._factory(manifest,tx,owner_scope)
            if factory.factory_id!='native.calculator.factory':raise CatalogContractError('configuration owner does not support this external factory')
            configured=factory.configured(staged['configuration'])
            if canonical_sha256(configured.configuration)!=configuration_hash or configured.configuration_schema.canonical_sha256!=configuration_schema_hash:
                raise CatalogContractError('configuration content hash differs')
            if tx.execute("SELECT 1 FROM native_generic_invocations WHERE deployment_id=? AND owner_scope=? AND state!='SUCCEEDED' LIMIT 1",(self.store.deployment_id,owner_scope)).fetchone():
                raise CatalogContractError('original synchronous calculator work unresolved')
            updated=configured.create_manifest(plugin_id,plugin_version)
            now=datetime.now(timezone.utc)
            # Configuration is a new fingerprint of the same package semantic
            # version. Archive both complete manifests in original domain events.
            # Epoch advancement fences every previously returned exact object.
            states=([PluginLifecycleState.DISABLED,PluginLifecycleState.VALIDATED] if lifecycle.state is PluginLifecycleState.VALIDATED
                else [PluginLifecycleState.UNAVAILABLE,PluginLifecycleState.VALIDATED] if lifecycle.state in {PluginLifecycleState.ENABLED,PluginLifecycleState.READY,PluginLifecycleState.DEGRADED}
                else [PluginLifecycleState.VALIDATED])
            records=[];next_record=lifecycle
            for state in states:
                next_record=next_record.transition(state,expected_revision=next_record.revision,reason_code='configuration_revalidated',occurred_at=now)
                if state is PluginLifecycleState.VALIDATED:next_record=replace(next_record,plugin_fingerprint=updated.fingerprint.fingerprint)
                records.append(next_record)
            tx.execute('UPDATE generic_plugin_configurations SET schema_json=?,configuration_json=?,configuration_hash=? WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?',
                (_json(asdict(configured.configuration_schema)),_json(configured.configuration),configuration_hash,*key))
            tx.execute('UPDATE generic_capability_plugins SET manifest_json=?,plugin_fingerprint=?,lifecycle_json=? WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?',
                (_json(asdict(updated)),updated.fingerprint.fingerprint,_json(lifecycle_document(next_record)),*key))
            payload={'owner_scope':owner_scope,'plugin_id':plugin_id,'plugin_version':plugin_version,'prior_manifest':asdict(manifest),
                'manifest':asdict(updated),'lifecycle':lifecycle_document(next_record),'configuration_ref':configuration_ref,
                'drain_boundary':'original_store_synchronous_calculator_commit','pending':0}
            event_id=self.store._append_event(tx,'generic-plugin:'+owner_scope+':'+plugin_id,'generic.plugin_configuration_applied',principal_ref,payload,correlation_id=correlation_id)
            for record in records:
                self.store._append_event(tx,'generic-plugin:'+owner_scope+':'+plugin_id,'generic.plugin_lifecycle_changed',principal_ref,lifecycle_document(record),correlation_id=correlation_id)
            result={'operation_id':event_id,'state':'COMPLETED','lifecycle':lifecycle_document(next_record),'manifest':asdict(updated)}
            result=json.loads(_json(result))
            tx.execute('INSERT INTO generic_capability_management_idempotency VALUES(?,?,?,?,?,?)',
                (self.store.deployment_id,owner_scope,principal_ref,idempotency_key,request_hash,_json(result)))
            tx.commit();return result

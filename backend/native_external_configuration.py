"""Immutable external configuration replacement in the original catalog owner.

Endpoint edits, validation and publication belong to ControlServices. This
command binds its already published exact configuration to a new plugin version.
"""
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
import json

from src.domain.generic_capabilities.catalog import (
    CatalogContractError, CapabilitySchema, PluginLifecycleRecord, PluginLifecycleState, canonical_sha256,
)
from .native_plugin_catalog import decode_manifest, decode_lifecycle, lifecycle_document, _json


def replacement_schema(factory):
    return CapabilitySchema.create('native.external.configuration-replacement','1.0.0',{
        'type':'object','additionalProperties':False,'required':['replacement_plugin_version','endpoint_pin'],
        'properties':{'replacement_plugin_version':{'type':'string'},'endpoint_pin':factory.configuration_schema.document}})


def replacement_factory(catalog, tx, owner_scope, manifest, configuration):
    if (type(configuration) is not dict or set(configuration) != {'replacement_plugin_version', 'endpoint_pin'}
            or not manifest.factory_id.startswith('native.external.')):
        raise CatalogContractError('external REPLACE requires replacement_plugin_version and endpoint_pin')
    for factory in tuple(catalog.factories.values()):
        if (getattr(factory, 'scope', None) == owner_scope
                and getattr(factory, 'capability', None) == manifest.capabilities[0].capability_id
                and factory.configuration == configuration['endpoint_pin']):
            factory.assert_current(tx)
            updated = factory.create_manifest(manifest.plugin_id, configuration['replacement_plugin_version'])
            if updated.plugin_version == manifest.plugin_version:
                raise CatalogContractError('external replacement requires a new immutable plugin version')
            return factory, updated
    raise CatalogContractError('replacement endpoint pin is not a current composed published Control configuration')


def replace_external(owner, request):
    catalog, store = owner.catalog, owner.store
    scope, plugin, version = (request[k] for k in ('owner_scope', 'plugin_id', 'plugin_version'))
    stored = catalog.read_plugin(owner_scope=scope, plugin_id=plugin, plugin_version=version)
    if stored is None:
        raise CatalogContractError('configuration plugin absent')
    original = decode_manifest(stored['manifest'])
    request_hash = canonical_sha256(request)
    key = (store.deployment_id, scope, plugin, version)
    # Existing exact invocations share this gate. No provider I/O is performed.
    with catalog._gate(original), store._write_lock, closing(store.connect()) as tx:
        tx.execute('BEGIN IMMEDIATE')
        catalog._authority(tx, scope, request['principal_ref'], request['authority_ref'])
        prior = tx.execute('SELECT request_hash,result_json FROM generic_capability_management_idempotency WHERE deployment_id=? AND owner_scope=? AND principal_ref=? AND idempotency_key=?',
            (store.deployment_id, scope, request['principal_ref'], request['idempotency_key'])).fetchone()
        if prior:
            if prior['request_hash'] != request_hash:
                raise CatalogContractError('configuration idempotency conflict')
            return json.loads(prior['result_json'])
        row = tx.execute('SELECT manifest_json,lifecycle_json FROM generic_capability_plugins WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?', key).fetchone()
        manifest, lifecycle = decode_manifest(json.loads(row[0])), decode_lifecycle(json.loads(row[1]))
        if lifecycle.revision != request['expected_lifecycle_revision'] or lifecycle.state is PluginLifecycleState.RETIRED:
            raise CatalogContractError('configuration lifecycle CAS changed or retired')
        event = tx.execute("SELECT actor_id,payload_json FROM domain_events WHERE event_id=? AND event_type='generic.plugin_configuration_staged'", (request['configuration_ref'],)).fetchone()
        if event is None or event['actor_id'] != request['principal_ref']:
            raise CatalogContractError('original configuration reference unavailable')
        staged = json.loads(event['payload_json'])
        if any(staged.get(k) != request[k] for k in ('owner_scope','plugin_id','plugin_version','configuration_hash','configuration_schema_hash','secret_reference_set_hash')):
            raise CatalogContractError('configuration reference scope/hash/schema/secret set differs')
        factory, updated = replacement_factory(catalog, tx, scope, manifest, staged['configuration'])
        if (canonical_sha256(staged['configuration']) != request['configuration_hash']
                or replacement_schema(factory).canonical_sha256 != request['configuration_schema_hash']
                or factory.secret_reference_set_hash != request['secret_reference_set_hash']):
            raise CatalogContractError('replacement configuration content/secret pin differs')
        # Use the original effect owner's unresolved states, including UNKNOWN.
        if tx.execute("SELECT 1 FROM external_attempts WHERE owner_scope=? AND endpoint_id=? AND capability=? AND status NOT IN ('COMPLETED','FAILED') LIMIT 1",
                (scope, manifest.provider_id.removeprefix('endpoint:'), manifest.capabilities[0].capability_id)).fetchone():
            raise CatalogContractError('original external effect unresolved; replacement cannot replay UNKNOWN')
        factory.assert_drained(tx, scope)
        new_key = (store.deployment_id, scope, plugin, updated.plugin_version)
        if tx.execute('SELECT 1 FROM generic_capability_plugins WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?', new_key).fetchone():
            raise CatalogContractError('replacement semantic version is immutable and already registered')
        now = datetime.now(timezone.utc)
        retired = lifecycle.transition(PluginLifecycleState.RETIRED, expected_revision=lifecycle.revision,
            reason_code='configuration_replaced', occurred_at=now)
        discovered = PluginLifecycleRecord(scope, plugin, updated.plugin_version, 1, PluginLifecycleState.DISCOVERED,
            0, updated.fingerprint.fingerprint, 'configuration_replacement_registered', now)
        validated = discovered.transition(PluginLifecycleState.VALIDATED, expected_revision=1,
            reason_code='exact_factory_validated', occurred_at=now)
        tx.execute('UPDATE generic_capability_plugins SET lifecycle_json=? WHERE deployment_id=? AND owner_scope=? AND plugin_id=? AND plugin_version=?', (_json(lifecycle_document(retired)), *key))
        tx.execute('INSERT INTO generic_capability_plugins VALUES(?,?,?,?,?,?,?)', (*new_key, _json(asdict(updated)), updated.fingerprint.fingerprint, _json(lifecycle_document(validated))))
        tx.execute('INSERT INTO generic_plugin_configurations VALUES(?,?,?,?,?,?,?)', (*new_key, _json(asdict(factory.configuration_schema)), _json(factory.configuration), canonical_sha256(factory.configuration)))
        payload = {'owner_scope':scope,'plugin_id':plugin,'plugin_version':version,'prior_manifest':asdict(manifest),
            'manifest':asdict(updated),'lifecycle':lifecycle_document(validated),'replaced_lifecycle':lifecycle_document(retired),
            'configuration_ref':request['configuration_ref'],'drain_boundary':'original_external_attempts','pending':0}
        event_id = store._append_event(tx,'generic-plugin:'+scope+':'+plugin,'generic.plugin_configuration_applied',request['principal_ref'],payload,correlation_id=request['correlation_id'])
        for record in (retired, discovered, validated):
            store._append_event(tx,'generic-plugin:'+scope+':'+plugin,'generic.plugin_lifecycle_changed',request['principal_ref'],lifecycle_document(record),correlation_id=request['correlation_id'])
        result = json.loads(_json({'operation_id':event_id,'state':'COMPLETED','lifecycle':lifecycle_document(validated),
            'replaced_lifecycle':lifecycle_document(retired),'manifest':asdict(updated)}))
        tx.execute('INSERT INTO generic_capability_management_idempotency VALUES(?,?,?,?,?,?)',
            (store.deployment_id,scope,request['principal_ref'],request['idempotency_key'],request_hash,_json(result)))
        tx.commit()
        return result

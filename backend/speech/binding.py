"""Resolve voice authority before any speech module is called."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import json

from ..domain import DomainFault, scope_contains
from ..tts_lineage import sample_binding, revalidate_sample
from ..voice_policy import voice_forbidden
from . import expression
from .contracts import SpeechError


def persona_binding(persona_id, parameters):
    if not persona_id:
        raise DomainFault(409,'PERSONA_VOICE_IDENTITY_REQUIRED','configuration','Persona voice identity is unavailable')
    if voice_forbidden(parameters):
        raise DomainFault(403,'PERSONA_VOICE_DISABLED','authorization','This Persona forbids voice tools')
    version = str(parameters.get('voice_version') or '1')
    identity = 'persona-voice:'+hashlib.sha256(f'{persona_id}|{version}'.encode()).hexdigest()[:24]
    profile = {'mode':str(parameters.get('voice_mode') or 'auto'),
        'instruct':str(parameters.get('voice_description') or ''),
        'sample_artifact_ref':str(parameters.get('voice_sample_artifact_ref') or ''),
        'seed':int(hashlib.sha256(identity.encode()).hexdigest()[:8],16),
        'voice_identity':identity,'voice_version':version}
    if parameters.get('voice_sample_transcript'):
        profile['ref_text'] = parameters['voice_sample_transcript']
    fingerprint = hashlib.sha256(json.dumps(profile,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return {'persona_id':persona_id,'voice_identity':identity,'voice_version':version,'fingerprint':fingerprint,'profile':profile}


def operation_origin(store, principal, handle_id):
    """The root's admitted channel wins over Helper-local projections or tool args."""
    if not handle_id:
        return None
    visited, origin = set(), None
    with store.connect() as tx:
        helpers = tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='helpers'").fetchone()
        while handle_id:
            if handle_id in visited:
                raise DomainFault(409,'VOICE_ORIGIN_INVALID','configuration','Cyclic Helper ancestry')
            visited.add(handle_id)
            operation = tx.execute('SELECT owner_scope,kind FROM operations WHERE handle_id=?',(handle_id,)).fetchone()
            if not operation or operation['owner_scope'] != principal.owner_scope:
                raise DomainFault(403,'VOICE_ORIGIN_SCOPE_MISMATCH','authorization','Speech origin is not owned by caller')
            parent = tx.execute("SELECT parent_operation_id FROM helpers WHERE 'helper-operation-'||helper_id=? AND owner_scope=?",
                                (handle_id,principal.owner_scope)).fetchone() if helpers else None
            if parent:
                handle_id = parent[0]
                continue
            event = tx.execute("SELECT payload_json FROM domain_events WHERE stream_id=? AND event_type='persona.resolved' ORDER BY stream_seq DESC LIMIT 1",
                               ('chain:'+handle_id,)).fetchone()
            if event:
                origin = json.loads(event[0])
                origin['root_operation_id'] = handle_id
                origin['local_voice_design'] = origin.get('channel') == 'web-local-agent' and operation['kind'] == 'agent_runtime_task'
            break
    return origin


def operation_parameters(store, principal, handle_id):
    origin = operation_origin(store, principal, handle_id)
    if not origin or not origin.get('persona'):
        raise DomainFault(409,'VOICE_ORIGIN_REQUIRED','configuration','Task Persona snapshot is missing')
    snapshot = origin['persona']
    parameters = dict(snapshot.get('parameters') or {})
    parameters['_persona_id'] = snapshot.get('id') or snapshot.get('stable_id')
    parameters['_voice_version'] = str(parameters.get('voice_version') or '1')
    return parameters


def resolved_voice(control, principal, binding):
    profile = deepcopy(binding['profile'])
    sample = None
    if profile.get('mode') == 'clone':
        reference = profile.get('sample_artifact_ref')
        reader = persona_reference_reader(control, principal, binding['persona_id'], reference)
        sample = sample_binding(control, reader, reference)
        if sample and reader.owner_scope != principal.owner_scope:
            sample['persona_authority'] = binding['persona_id']
    if profile.get('mode') == 'clone' and (not sample or not profile.get('ref_text')):
        raise DomainFault(422,'PERSONA_VOICE_SAMPLE_REQUIRED','configuration','Persona cloning requires its reference audio and exact transcript')
    if not sample and not profile.get('instruct','').strip():
        raise DomainFault(422,'PERSONA_VOICE_UNCONFIGURED','configuration','Configure this Persona voice; endpoint defaults cannot replace it')
    profile.update(ref_audio=sample['path'] if sample else None,
                   reference_hash=sample['source_hash'] if sample else None,
                   fingerprint=binding['fingerprint'],locked=True)
    # A fixed clone reference carries speaker identity. Free design prose is not
    # repeated over it; the request can only add compiled expression directions.
    if sample:
        profile['instruct'] = ''
    return profile, sample


def persona_reference_reader(control, principal, persona_id, reference):
    """A published Persona carries its reference across its bound child scopes.

    This does not widen arbitrary Artifact tools: only the application's bound
    Persona reference may be read, and original Artifact visibility is checked.
    """
    with control.store.connect() as tx:
        source = tx.execute('SELECT owner_scope FROM artifacts WHERE artifact_id=?',
                            (str(reference).removeprefix('artifact:'),)).fetchone()
        if not source or source['owner_scope'] == principal.owner_scope:
            return principal
        persona = tx.execute('SELECT owner_scope FROM persona_records_v2 WHERE persona_id=?',(persona_id,)).fetchone()
        versions = tx.execute('SELECT parameters_json FROM persona_records_v2 WHERE persona_id=? '
            'UNION ALL SELECT parameters_json FROM persona_published_versions_v2 WHERE persona_id=?',
            (persona_id,persona_id)).fetchall()
    accessible = lambda a,b: scope_contains(a,b) or scope_contains(b,a)
    if (not persona or not accessible(persona['owner_scope'],principal.owner_scope)
            or not accessible(persona['owner_scope'],source['owner_scope'])
            or not any(json.loads(row[0]).get('voice_sample_artifact_ref') == reference for row in versions)):
        raise DomainFault(403,'PERSONA_SAMPLE_SCOPE_MISMATCH','authorization','Reference is not owned by the bound Persona')
    return replace(principal,owner_scope=source['owner_scope'])


def revalidate_reference(control, principal, sample):
    if sample and sample.get('persona_authority'):
        reader = persona_reference_reader(control,principal,sample['persona_authority'],sample['source_ref'])
        revalidate_sample(control,reader,{key:value for key,value in sample.items() if key!='persona_authority'})
    else:
        revalidate_sample(control,principal,sample)


def artifact_parent(principal, sample):
    # The Artifact parent graph is scope-local. Cross-scope Persona references
    # remain versioned/revocable through tts_sample_lineage, without a fake parent.
    return (sample['source_ref']+'@'+str(sample['source_version'])
            if sample and sample['source_owner_scope']==principal.owner_scope else None)


def verify_response(response, profile):
    expected = {'voice_identity':profile['voice_identity'], 'voice_version':profile['voice_version'],
                'voice_fingerprint':profile['fingerprint'], 'reference_hash':profile.get('reference_hash')}
    if any(response.get(key) != value for key, value in expected.items()):
        raise DomainFault(409,'TTS_VOICE_IDENTITY_MISMATCH','conflict','Speech module returned a different voice binding')


def verify_persona_audio(store, artifact_ref, parameters):
    """Forwarded recordings are allowed; generated Persona speech needs provenance."""
    with store.connect() as tx:
        row = tx.execute('SELECT transform FROM artifact_metadata WHERE artifact_id=?', (artifact_ref.split(':',1)[-1],)).fetchone()
        if not row or row['transform'] != 'tts':
            return
        exists = tx.execute("SELECT 1 FROM sqlite_master WHERE name='tts_sample_lineage'").fetchone()
        saved = tx.execute('SELECT lineage_json FROM tts_sample_lineage WHERE artifact_id=? AND revoked=0',
                           (artifact_ref.split(':',1)[-1],)).fetchone() if exists else None
    expected = persona_binding(parameters.get('_persona_id'),parameters)
    lineage = json.loads(saved[0]) if saved else {}
    if lineage.get('voice_fingerprint') != expected['fingerprint'] or lineage.get('voice_identity') != expected['voice_identity']:
        raise DomainFault(409,'TTS_VOICE_IDENTITY_MISMATCH','conflict','Generated voice message does not use this task Persona voice')
    sample = lineage.get('sample')
    if sample:
        with store.connect() as tx:
            current = tx.execute('SELECT status,version,blob_hash FROM artifacts WHERE artifact_id=?',
                (sample['source_ref'].removeprefix('artifact:'),)).fetchone()
        if (not current or current['status']!='COMMITTED' or current['version']!=sample['source_version']
                or current['blob_hash']!=sample['source_hash']):
            raise DomainFault(409,'TTS_SAMPLE_CHANGED','conflict','Generated audio reference is no longer available')


def verify_task_audio(store, principal, handle_id, artifacts):
    with store.connect() as tx:
        refs = [item['artifact_ref'] for item in artifacts if tx.execute(
            "SELECT 1 FROM artifact_metadata WHERE artifact_id=? AND transform='tts'",
            (item['artifact_ref'].removeprefix('artifact:'),)).fetchone()]
    if refs:
        parameters = operation_parameters(store,principal,handle_id)
        for ref in refs:
            verify_persona_audio(store,ref,parameters)


def prepare_tool(store, control, principal, handle_id, arguments, configuration):
    origin = operation_origin(store, principal, handle_id)
    if not origin:
        raise DomainFault(409,'VOICE_ORIGIN_REQUIRED','configuration','Resolve the task Persona/channel before speech synthesis')
    parameters = (origin.get('persona') or {}).get('parameters') or {}
    if voice_forbidden(parameters):
        raise DomainFault(403,'PERSONA_VOICE_DISABLED','authorization','This Persona forbids voice tools')
    local = origin.get('local_voice_design') is True
    try:
        prosody = expression.validate(arguments.get('prosody'), local=local)
    except SpeechError as exc:
        raise DomainFault(422,'TTS_EXPRESSION_INVALID','validation',str(exc)) from exc
    if local:
        profile_ref = str(arguments.get('voice_profile_ref') or 'default')
        profiles = configuration.get('voice_profiles') or {}
        if profile_ref not in profiles and profile_ref not in {'default','voice:default'}:
            raise DomainFault(422,'TTS_VOICE_PROFILE_UNKNOWN','validation','Local voice profile is not configured')
        profile = deepcopy(profiles.get(profile_ref) or {})
        reference = arguments.get('sample_artifact_ref') or profile.get('sample_artifact_ref')
        sample = sample_binding(control, principal, reference)
        ref_text = arguments.get('reference_transcript') or profile.get('ref_text')
        if bool(sample) != bool(ref_text):
            raise DomainFault(422,'TTS_REFERENCE_PAIR_REQUIRED','validation','Reference audio and exact transcript must be supplied together')
        profile.update(ref_audio=sample['path'] if sample else None, ref_text=ref_text,
            reference_hash=sample['source_hash'] if sample else None, locked=False,
            instruct='' if sample else str(profile.get('instruct') or configuration.get('design_instruct') or '自然清晰的声音。'),
            seed=prosody.pop('seed', profile.get('seed',42)), voice_identity='local-process',voice_version='1')
        profile['instruct'] = '\n'.join(s for s in (profile['instruct'],prosody.pop('instruction','')) if s)
        profile['fingerprint'] = hashlib.sha256(json.dumps({k:v for k,v in profile.items() if k!='ref_audio'},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    else:
        if arguments.get('voice_profile_ref') not in (None,'','default','voice:default') or arguments.get('sample_artifact_ref') or arguments.get('reference_transcript'):
            raise DomainFault(422,'PERSONA_VOICE_OVERRIDE_FORBIDDEN','validation','This task must use its Persona voice; choose only expression parameters')
        persona = origin['persona']
        binding = persona_binding(persona.get('id') or persona.get('stable_id'),parameters)
        profile, sample = resolved_voice(control, principal, binding)
        profile_ref = 'persona-runtime:'+binding['fingerprint']
    voice_binding = {k:profile.get(k) for k in ('voice_identity','voice_version','fingerprint','reference_hash','locked')}
    voice_binding.update(sample={k:v for k,v in sample.items() if k!='path'} if sample else None,
                         reference_transcript=profile.get('ref_text'),root_operation_id=origin['root_operation_id'])
    payload = {'transcript':arguments.get('transcript'),'voice_profile_ref':profile_ref,
        'language':arguments.get('language') or 'auto','prosody':prosody,
        'format':arguments.get('format') or 'wav','voice_binding':voice_binding}
    return payload, {**configuration,'resolved_voice':profile}, profile_ref, profile, sample

"""Actual voice-sample identity attached to the original Artifact owner outputs."""
import hashlib
import json
from .domain import DomainFault, utc_now


def sample_binding(control, principal, reference):
    if not reference:
        return None
    if not isinstance(reference, str) or not reference.startswith('artifact:'):
        raise DomainFault(422, 'TTS_SAMPLE_REFERENCE_INVALID', 'validation', 'Voice sample must be an Artifact')
    row, path = control.artifact(principal, reference[9:])
    if not str(row['media_type']).startswith('audio/'):
        raise DomainFault(422, 'TTS_SAMPLE_AUDIO_REQUIRED', 'validation', 'Voice sample must contain audio')
    # The original legacy Artifact parent graph requires a common owner.
    if row['owner_scope'] != principal.owner_scope:
        raise DomainFault(403, 'TTS_SAMPLE_OWNER_MISMATCH', 'authorization', 'Voice sample must belong to this owner scope')
    return {'source_ref': reference, 'source_version': row['version'],
            'source_hash': row['blob_hash'], 'source_bytes': row['size'],
            'source_owner_scope': row['owner_scope'], 'path': str(path)}


def revalidate_sample(control, principal, sample):
    if sample and sample_binding(control, principal, sample['source_ref']) != sample:
        raise DomainFault(409, 'TTS_SAMPLE_CHANGED', 'conflict', 'Voice sample changed during generation')


def record_lineage(store, artifact_ref, principal, transcript, endpoint_id, *,
                   sample=None, voice_profile=None, voice_version=None, language=None, prosody=None,
                   voice_identity=None, voice_fingerprint=None, reference_hash=None):
    artifact_id = artifact_ref.split(':', 1)[1]
    text_hash = hashlib.sha256(transcript.encode('utf-8')).hexdigest()
    sample_id = sample['source_ref'].split(':', 1)[1] if sample else artifact_id
    now = utc_now()
    lineage = {'type': 'tts_generation', 'sample_id': sample_id,
        'source_text_hash': text_hash, 'voice_profile': voice_profile,
        'voice_version': voice_version, 'language': language, 'prosody': prosody or {},
        'voice_identity': voice_identity, 'voice_fingerprint': voice_fingerprint,
        'reference_hash': reference_hash,
        'authority': principal.principal_id, 'owner_scope': principal.owner_scope,
        'generated_at': now, 'endpoint_id': endpoint_id, 'revoked': False,
        'sample': {k:v for k,v in sample.items() if k != 'path'} if sample else None,
        'voice_mode': 'clone' if sample else 'design'}
    with store._write_lock, store.connect() as connection:
        connection.execute('''CREATE TABLE IF NOT EXISTS tts_sample_lineage(
            artifact_id TEXT PRIMARY KEY,sample_id TEXT NOT NULL,source_text_hash TEXT NOT NULL,
            voice_profile TEXT,language TEXT,prosody_json TEXT,authority TEXT NOT NULL,
            generated_at TEXT NOT NULL,endpoint_id TEXT NOT NULL,revoked INTEGER NOT NULL DEFAULT 0,
            revoked_at TEXT,lineage_json TEXT NOT NULL,
            FOREIGN KEY(artifact_id) REFERENCES artifacts(artifact_id))''')
        connection.execute('CREATE INDEX IF NOT EXISTS idx_tts_sample_lineage_sample_id ON tts_sample_lineage(sample_id)')
        connection.execute('INSERT INTO tts_sample_lineage VALUES(?,?,?,?,?,?,?,?,?,?,NULL,?)',
            (artifact_id,sample_id,text_hash,voice_profile,language,json.dumps(prosody or {}),
             principal.principal_id,now,endpoint_id,0,json.dumps(lineage)))
    return lineage

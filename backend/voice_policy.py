"""Voice preference is intent guidance at zero and an admission rule at -1."""
from __future__ import annotations

import json


def voice_forbidden(parameters: dict) -> bool:
    from .specialist_only_profile import forbidden_tool
    if forbidden_tool("speech.tts"):
        return True
    return parameters.get('voice_reply_preference', 0) == -1


def voice_guidance(parameters: dict, channel: str = '') -> str:
    from .specialist_only_profile import forbidden_tool
    if forbidden_tool("speech.tts"):
        return ''
    if voice_forbidden(parameters):
        return ('\nVoice tools are disabled for this Persona. Do not synthesize speech, '
                'call any speech tool, delegate voice generation, or use another tool to bypass this setting. '
                'Explain the limitation naturally if requested; text work remains available.')
    authority = ('Only this local-assistant process may design or clone a different speaker with an accessible '
                 'sample_artifact_ref plus exact reference_transcript, or prosody.instruction and seed. '
                 if channel == 'web-local-agent' else
                 'All speech, including narration/audio files and delegated work, uses this task Persona voice. '
                 'Do not select another speaker, reference sample, seed, pitch or accent. '
                 'Missing voice configuration requires repair, never an endpoint default substitute. ')
    return ('\nVoice reply preference controls spontaneous voice only. At 0, do not spontaneously '
            'send voice, but fulfill user requests for spoken replies, narration or audio files using speech.tts. '
            + authority +
            'The speech module supports Chinese and English; language does not correct an accent. '
            'Autonomously choose structured prosody emotion, intensity, pace, energy, delivery, pause_ms, '
            'volume_db and exposed sampling controls when useful. Keep the speaker identity unchanged. '
            'Use inline [笑]/[叹气]/[咳嗽]/[清嗓子] or (laugh)/(sigh)/(cough)/(clears throat) only when fitting. '
            'Pure reference cloning uses cfg_scale=1; add expression choices for directed delivery. '
            'Decide voice message versus downloadable audio file from the user intent, independently '
            'of content type. Generate real audio before claiming it exists, and select the audio Artifact '
            'for delivery. For an audio file, keep the brief accompanying explanation as text. '
            'Use the exact requested spoken text in the transcript; do not narrate a delivery acknowledgment. '
            'Never use a shell or Python to bypass the configured speech provider.')


def operation_voice_forbidden(store, principal, handle_id) -> bool:
    if not handle_id:
        return False
    visited = set()
    with store.connect() as connection:
        helpers_exist = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='helpers'").fetchone()
        while handle_id and handle_id not in visited:
            visited.add(handle_id)
            operation = connection.execute('SELECT owner_scope FROM operations WHERE handle_id=?', (handle_id,)).fetchone()
            if operation is None or operation['owner_scope'] != principal.owner_scope:
                break
            event = connection.execute(
                "SELECT payload_json FROM domain_events WHERE stream_id=? AND event_type='persona.resolved' ORDER BY stream_seq DESC LIMIT 1",
                ('chain:' + handle_id,)).fetchone()
            if event and voice_forbidden((json.loads(event[0]).get('persona') or {}).get('parameters') or {}):
                return True
            parent = connection.execute(
                "SELECT parent_operation_id FROM helpers WHERE 'helper-operation-'||helper_id=? AND owner_scope=?",
                (handle_id, principal.owner_scope)).fetchone() if helpers_exist else None
            handle_id = parent[0] if parent else None
    return False


def require_voice_tools(store, principal, handle_id):
    if operation_voice_forbidden(store, principal, handle_id):
        from .domain import DomainFault
        raise DomainFault(403, 'PERSONA_VOICE_DISABLED', 'authorization',
                          'This Persona forbids voice tools; continue with allowed text work')

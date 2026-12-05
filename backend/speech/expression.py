"""Speaker-independent choices. Free voice instructions belong only to local work."""
from copy import deepcopy
import math
import re

from .contracts import SpeechError

WORDS = {
    'emotion': {'neutral': '平静自然', 'happy': '开心', 'sad': '难过', 'excited': '兴奋',
                'serious': '认真', 'comforting': '安慰', 'playful': '俏皮', 'curious': '好奇',
                'surprised': '惊讶', 'angry': '生气', 'shy': '害羞', 'affectionate': '亲昵'},
    'intensity': {'subtle': '情感轻微', 'moderate': '情感适中', 'strong': '情感明显'},
    'pace': {'slow': '语速稍慢', 'natural': '语速自然', 'brisk': '语速稍快'},
    'energy': {'soft': '表达轻柔', 'normal': '力度自然', 'lively': '表达有活力'},
    'delivery': {'conversation': '日常交谈', 'narration': '连贯叙述', 'announcement': '清楚宣告'},
}
ENGLISH = {
    'emotion': {'neutral':'neutral','happy':'happy','sad':'sad','excited':'excited','serious':'serious',
                'comforting':'comforting','playful':'playful','curious':'curious','surprised':'surprised',
                'angry':'angry','shy':'shy','affectionate':'affectionate'},
    'intensity': {'subtle':'subtle emotion','moderate':'moderate emotion','strong':'strong emotion'},
    'pace': {'slow':'slightly slower pace','natural':'natural pace','brisk':'slightly faster pace'},
    'energy': {'soft':'gentle delivery','normal':'normal energy','lively':'lively delivery'},
    'delivery': {'conversation':'conversational','narration':'narrative','announcement':'clear announcement'},
}
RANGES = {'cfg_scale': (.01, 10), 'temperature': (.1, 2), 'top_k': (1, 1024),
          'top_p': (.01, 1), 'repetition_penalty': (1, 2),
          'depth_temperature': (.1, 2), 'depth_top_k': (1, 1024), 'depth_top_p': (.01, 1),
          'pause_ms': (0, 2000), 'volume_db': (-12, 12)}
BOOLS = {'do_sample', 'depth_do_sample'}
INTEGERS = {'top_k', 'depth_top_k', 'pause_ms'}
PROPERTIES = {key: {'type': 'string', 'enum': list(values)} for key, values in WORDS.items()}
PROPERTIES.update({key: {'type': 'integer' if key in INTEGERS else 'number', 'minimum': bounds[0],
                          'maximum': bounds[1]} for key, bounds in RANGES.items()})
PROPERTIES.update({key: {'type': 'boolean'} for key in BOOLS})
IDENTITY_KEYS = {'instruction', 'seed'}


def schema(local=False):
    fields = deepcopy(PROPERTIES)
    if local:
        fields.update(instruction={'type':'string','maxLength':4000},
                      seed={'type':'integer','minimum':0,'maximum':4294967295})
    return {'type':'object', 'properties': fields, 'additionalProperties':False}


def validate(value, *, local=False):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SpeechError('prosody must be an object')
    extra = set(value) - set(PROPERTIES) - (IDENTITY_KEYS if local else set())
    if extra:
        raise SpeechError('Unsupported or voice-identity parameters: '+', '.join(sorted(extra))+
                          '; use emotion, intensity, pace, energy, delivery and supported sampling controls')
    for key, item in value.items():
        if key in WORDS and (not isinstance(item, str) or item not in WORDS[key]):
            raise SpeechError(f'{key} must be one of {list(WORDS[key])}')
        if key in RANGES:
            lo, hi = RANGES[key]
            if type(item) not in ({int} if key in INTEGERS else {int,float}) or not math.isfinite(item) or not lo <= item <= hi:
                raise SpeechError(f'{key} must be in [{lo}, {hi}]')
        if key in BOOLS and type(item) is not bool:
            raise SpeechError(f'{key} must be boolean')
        if key == 'seed' and (type(item) is not int or not 0 <= item <= 0xffffffff):
            raise SpeechError('seed must be uint32')
        if key == 'instruction' and (not isinstance(item, str) or len(item) > 4000):
            raise SpeechError('instruction must be text up to 4000 characters')
    return dict(value)


def instruction(choices, text):
    zh = bool(re.search(r'[\u3400-\u9fff]', text))
    words = WORDS if zh else ENGLISH
    parts = [words[key][choices[key]] for key in words if key in choices]
    if not parts:
        return ''
    prefix = '保持参考说话人的身份、音色和口音，只调整本次表达：' if zh else 'Keep the reference speaker identity, timbre and accent. Adjust only delivery: '
    return prefix + ('，' if zh else ', ').join(parts) + ('.' if not zh else '。')


def tool_schema():
    return {'type':'function', 'function': {'name':'speech.tts',
        'description': 'Generate spoken audio as a real WAV Artifact. Persona tasks always use their bound Persona voice; never change the speaker or reference. Decide emotion, intensity, pace, energy, delivery, pauses, volume and sampling in prosody. Inline [笑]/[叹气]/[咳嗽]/[清嗓子] or (laugh)/(sigh)/(cough)/(clears throat) are allowed. Only an authoritative local-assistant process may design/clone other voices using voice_profile_ref, sample_artifact_ref with exact reference_transcript, and prosody.instruction/seed. Preference 0 allows requested speech/audio files; -1 forbids speech. Choose voice message versus file according to user intent.',
        'parameters': {'type':'object','required':['transcript','idempotency_key'], 'additionalProperties':False,
            'properties': {'transcript':{'type':'string'},'idempotency_key':{'type':'string'},
                'language':{'type':'string','enum':['auto','zh','en']},
                'format':{'type':'string','enum':['wav']},'prosody':schema(True),
                'voice_profile_ref':{'type':'string'},'sample_artifact_ref':{'type':'string'},
                'reference_transcript':{'type':'string'}}}}}


def restrict_tool(value, local):
    value = deepcopy(value)
    props = value['function']['parameters']['properties']
    props['prosody'] = schema(local)
    if not local:
        value['function']['description'] = (
            'Generate a real WAV audio Artifact with this task Persona voice, also for audio files and delegated work. '
            'Choose expression and sampling through prosody; the speaker/reference/seed are bound by the application. '
            'Chinese/English; language labels do not change accent. Pure cloning defaults to cfg_scale=1; '
            'add emotion/pace/energy/delivery choices for guided expression. Use inline [笑]/[叹气]/[咳嗽]/[清嗓子] '
            'or (laugh)/(sigh)/(cough)/(clears throat) when useful. Preference 0 permits requested audio; -1 forbids it. '
            'Return the Artifact as a voice message or file according to user intent.')
        for key in ('voice_profile_ref','sample_artifact_ref','reference_transcript'):
            props.pop(key, None)
        value['function']['parameters']['required'] = [key for key in value['function']['parameters'].get('required',[]) if key in props]
    return value

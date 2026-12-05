"""Move per-input admission without dropping its scoped source or authority."""
from copy import deepcopy
import json

def relocate_execution_admission(messages, *, handle_id, admission=None):
    """Update checkpoint logical messages; never inspect user-supplied JSON as policy."""
    platform = None
    current = None
    for message in messages:
        source = message.get('_context_source') or {}
        if not isinstance(source, dict):
            continue
        ref = source.get('source_ref')
        try:
            value = json.loads(message.get('content') or '')
        except (ValueError, TypeError):
            continue
        if not isinstance(value, dict):
            continue
        if (source.get('kind') == 'capability_context' and source.get('trust') == 'platform_authority'
                and ref == 'operation:' + handle_id + ':platform'
                and isinstance(value.get('runtime_platform_facts'), dict)):
            platform = message, value
        if (source.get('kind') == 'current_turn_authority' and source.get('trust') == 'attributed_input'
                and ref == 'operation:' + handle_id + ':current-turn'
                and isinstance(value.get('current_turn_authority'), dict)):
            current = message, value
    if current is None:
        return False
    legacy = platform[1]['runtime_platform_facts'].get('qq_execution_admission') if platform else None
    selected = admission if admission is not None else legacy
    if selected is None:
        return False
    current[1]['current_turn_authority']['qq_execution_admission'] = deepcopy(selected)
    current[0]['content'] = json.dumps(current[1], ensure_ascii=False)
    if platform is not None:
        platform[1]['runtime_platform_facts'].pop('qq_execution_admission', None)
        platform[0]['content'] = json.dumps(platform[1], ensure_ascii=False)
    return True

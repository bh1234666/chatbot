"""Place typed client context without changing its authority or conversation history."""
from src.application.context_sources import sourced_message

# Order and placement are protocol properties, never supplied by the client.
PREFIX = ('persona', 'profile', 'format', 'address', 'reply_rules', 'image_menu', 'action_menu')
TAIL = ('behavior', 'reply_style', 'recent', 'workspace', 'memory', 'screen', 'plugin_catalog', 'plugin', 'attachment', 'receipt')

def project(rows, handle):
    if rows is None:
        return [], []
    from .domain import DomainFault
    def invalid():
        raise DomainFault(422, 'INVALID_CONTEXT_BLOCKS', 'validation', 'Invalid typed client context')
    if not isinstance(rows, list) or len(rows) > len(PREFIX + TAIL):
        invalid()
    by_kind = {}
    size = 0
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'kind','text'}:
            invalid()
        kind, text = row['kind'], row['text']
        if not isinstance(kind,str) or kind not in PREFIX + TAIL or kind in by_kind or not isinstance(text,str):
            invalid()
        size += len(text.encode('utf-8'))
        if size > 196608:
            invalid()
        by_kind[kind] = text
    def group(kinds):
        return [sourced_message({'role':'user','content':by_kind[k]},kind='client_'+k,
                source_ref='operation:'+handle+':client:'+k,trust='untrusted_data')
                for k in kinds if by_kind.get(k)]
    return group(PREFIX), group(TAIL)

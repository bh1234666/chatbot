"""Reuse the order of unchanged, independent data blocks before model I/O."""
from collections import OrderedDict
from hashlib import sha256
import json
from threading import Lock

from src.application.context_wire_projection import WireMessage


INDEPENDENT = frozenset({'account_memory_context', 'runtime_corpus_context'})
MENUS = frozenset({'client_image_menu','client_action_menu'})


def _block(message):
    source = message.source if isinstance(message, WireMessage) else None
    movable = (source.kind if source and (source.kind in MENUS or
               (source.kind in INDEPENDENT and not source.required))
               and source.source_type == 'untrusted_data'
               and message.get('role') == 'user' and isinstance(message.get('content'), str)
               and set(message) == {'role', 'content'} else None)
    raw = json.dumps(message, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return (sha256(raw).digest(), movable, len(raw))


class PrefixMatcher:
    def __init__(self):
        self._last = OrderedDict()
        self._lock = Lock()

    def arrange(self, messages, key, *, allow_moves=True):
        fresh = tuple(map(_block, messages))
        with self._lock:
            old = self._last.get(key, ())
        order = list(range(len(fresh)))
        pos = 0
        # Visit only while the complete provider prefix matches. A fixed block
        # mismatch is a hard barrier; moving anything after it cannot help.
        while pos < min(len(old), len(fresh)):
            if fresh[pos] == old[pos]:
                pos += 1
                continue
            if not allow_moves or not fresh[pos][1] or not old[pos][1]:
                break
            end = pos
            while end < len(fresh) and fresh[end][1] and (fresh[end][1] in MENUS) == (fresh[pos][1] in MENUS):
                end += 1
            remaining = dict.fromkeys(range(pos, end))
            buckets = {fresh[i]: i for i in remaining}
            matched = []
            for expected in old[pos:end]:
                idx = buckets.get(expected)
                if idx not in remaining:
                    break
                matched.append(idx)
                del remaining[idx]
            if matched:
                order[pos:end] = [*matched, *remaining]
            break
        final = tuple(fresh[i] for i in order)
        shared = 0
        for left, right in zip(old, final):
            if left != right:
                break
            shared += 1
        moved = sum(i != j for i, j in enumerate(order))
        receipt = {'previous_available': bool(old), 'scanned_blocks': len(fresh),
                   'matched_blocks': shared, 'matched_bytes': sum(x[2] for x in final[:shared]),
                   'moved_blocks': moved}
        return ([messages[i] for i in order] if moved else messages), final, receipt

    def confirm(self, key, blocks):
        # Store only hashes and lengths, never prompt text. Failed calls are
        # not useful evidence that a provider has seen a prefix.
        if len(blocks) > 2048:
            return
        with self._lock:
            self._last[key] = blocks
            self._last.move_to_end(key)
            if len(self._last) > 64:
                self._last.popitem(last=False)

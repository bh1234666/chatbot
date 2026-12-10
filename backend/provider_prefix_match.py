"""Reuse the order of unchanged, independent data blocks before model I/O."""
from collections import OrderedDict, defaultdict, deque
from hashlib import sha256
import json
from threading import Lock
from time import monotonic

from src.application.context_wire_projection import WireMessage
from .provider_prefix_store import MAX_LAYOUTS, PER_SCOPE, MAX_BLOCKS


INDEPENDENT = frozenset({'account_memory_context', 'runtime_corpus_context'})
MENUS = frozenset({'client_image_menu','client_action_menu'})
CATALOG = 'client_plugin_catalog'


def _block(message):
    source = message.source if isinstance(message, WireMessage) else None
    movable = (source.kind if source and (source.kind == CATALOG or source.kind in MENUS or
               (source.kind in INDEPENDENT and not source.required))
               and source.source_type == 'untrusted_data'
               and message.get('role') == 'user' and isinstance(message.get('content'), str)
               and set(message) == {'role', 'content'} else None)
    raw = json.dumps(message, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return (sha256(raw).digest(), movable, len(raw))


def _complete_history_pair(left,right):
    # Do not split a historical exchange or cross tools, live instructions,
    # legacy rows without a source, or an incomplete/different operation.
    refs=[]
    for msg,role in ((left,'user'),(right,'assistant')):
        if not isinstance(msg,WireMessage) or set(msg)!={'role','content'} or msg['role']!=role:
            return False
        src=msg.source
        if (src.kind!='conversation_history' or src.required or src.native_role!=role
                or src.source_type!='untrusted_data' or not isinstance(msg['content'],str)
                or not src.source_ref.startswith('operation:') or not src.source_ref.endswith(':history:'+role)):
            return False
        refs.append(src.source_ref.rsplit(':history:',1)[0])
    return refs[0]==refs[1]


class PrefixMatcher:
    def __init__(self, *, clock=monotonic, ttl=120):
        self._last = OrderedDict()
        self._accepted = OrderedDict()
        self._lock = Lock()
        self._clock = clock
        self._ttl = ttl
        self._archive = None

    def bind_archive(self, db_path):
        from .provider_prefix_store import ArchivePrefixStore
        archive = ArchivePrefixStore(db_path)
        with self._lock:
            # A new runtime binding is a new lifetime even when the URI is reused.
            self._last.clear();self._accepted.clear()
            self._archive = archive

    def _snapshot(self, key):
        with self._lock:
            now = self._clock()
            return self._archive, {blocks:'process' for (scope,blocks),until in reversed(self._last.items())
                                   if scope==key and until>now}

    def recent(self,key,binding):
        with self._lock:
            if binding is not self._archive:return None
            now=self._clock()
            hits={d for (scope,d),until in self._accepted.items() if scope==key and until>now}
        if binding is not None:
            persisted=binding.recent(key)
            if persisted is None:return None
            hits.update(persisted)
        return hits

    def accepted(self,key,binding,rows):
        digests={self.source_digest(r) for r in rows}
        if not digests:return
        with self._lock:
            if binding is not self._archive:return
            now=self._clock()
            for d in digests:
                self._accepted[(key,d)]=now+30;self._accepted.move_to_end((key,d))
            while len(self._accepted)>4096:self._accepted.popitem(last=False)
        if binding is not None:binding.record(key,digests)

    @staticmethod
    def source_digest(row):
        return sha256(json.dumps(row,ensure_ascii=False,separators=(',',':')).encode()).digest()

    def paths(self,key):
        binding,paths=self._snapshot(key)
        if binding is not None:
            for remaining,blocks in binding.read(key,self._ttl):
                if remaining>0:paths.setdefault(blocks,'archive')
        return binding,paths

    @staticmethod
    def scope_key(endpoint,model,tools,options,context):
        from .prompt_metrics import fingerprint
        owner, conversation, stage = (context.get(k) for k in ('owner_scope','conversation_id','stage'))
        channel = context.get('channel')
        operation = context.get('operation_id')
        group = context.get('group_id')
        archive = context.get('archive_id')
        # Missing channel or incomplete group binding: scope reuse to this operation.
        fence = operation if not channel or (channel == 'qq' and not (group and archive)) else None
        if (not all(isinstance(k,str) and k for k in (owner,conversation,stage))
                or ((not channel or (channel == 'qq' and not (group and archive))) and not fence)):
            return None
        return fingerprint([endpoint,model,owner,conversation,channel,stage,archive,group,
                           context.get('lane'),context.get('account_id'),fence,tools,options])

    def finalize(self, messages, tools, view, budget, *, endpoint, model, options, context):
        """The one provider layout boundary. Witnesses contain hashes, never source text."""
        from .prompt_metrics import fingerprint
        from src.application.context_token_estimator import estimate_bound_input
        if endpoint is None:
            view['history_prefix_match'] = {'enabled':False,'reason':'unbound_provider_route'}
            return messages, None
        key=self.scope_key(endpoint,model,tools,options,context)
        if key is None:
            view['history_prefix_match'] = {'enabled':False,'reason':'unbound_scope'}
            return messages,None
        channel,stage=context.get('channel'),context.get('stage')
        original = messages
        folded = 0
        # This legacy projection describes historical menu text, not an alternate planner.
        if channel == 'web-local-agent' and stage == 'runtime_execution':
            from .web_wire_context import fold_history_menus
            messages, folded = fold_history_menus(messages)
        estimate = None
        rejected = 0
        def admissible(candidate):
            nonlocal estimate, rejected
            if candidate is original:
                return True  # Already admitted by the assembler using this request binding.
            counted = estimate_bound_input(candidate,tools)
            if counted.estimator != view['token_estimator'] or counted.estimated_input_tokens > budget:
                rejected += 1
                return False
            estimate = counted
            return True
        # Bind reads, both budget alternatives and the eventual successful
        # response to the same archive lifetime. Do not lock across file or model I/O.
        binding, paths = self._snapshot(key)
        fresh = tuple(map(_block, messages))
        if binding is not None and any(k for _,k,_ in fresh):
            for remaining,blocks in binding.read(key,self._ttl):
                if remaining>0:
                    paths.setdefault(blocks,'archive')
        selected = self._arrange(messages, fresh, paths, admit=admissible)
        if selected is None:
            # Even unpermuted folded history failed admission. Keep original bytes and metadata.
            selected = self._arrange(original,tuple(map(_block,original)),paths,allow_moves=False)
        candidate, blocks, receipt = selected
        if estimate is not None:
            view.update(folded_history_menus=folded,payload_bytes=estimate.payload_bytes,
                estimated_input_tokens=estimate.estimated_input_tokens,token_estimate=estimate.manifest(),
                payload_sha256=sha256(json.dumps(candidate,ensure_ascii=False,
                    separators=(',',':')).encode()).hexdigest())
        if rejected:
            receipt.update(layout_rejected_by_budget=True,budget_rejected_layouts=rejected)
        view['history_prefix_match'] = {'enabled':True,**receipt}
        return candidate, (key,blocks,binding)

    def _arrange(self, messages, fresh, paths, *, allow_moves=True, admit=None):
        # Each live witness proposes one current ordering. Rank distinct permutations
        # first, so expensive bound tokenization runs only until a feasible one wins.
        ranked = {}
        identity = ()
        def propose(order, count, size, moved, source):
            score = (size,-moved)
            if order not in ranked or score > ranked[order][0]:
                ranked[order] = (score,count,size,moved,source)
        propose(identity,0,0,0,next(iter(paths.values()),None))
        for old,source in paths.items():
            order,final,count,size,moved=self._layout(messages,fresh,old,allow_moves)
            propose(tuple(order) if moved else identity,count,size,moved,source)
            if moved:
                base_count, base_size = self._shared(old,fresh)
                propose(identity,base_count,base_size,0,source)
        for order,(_,count,size,moved,source) in sorted(ranked.items(),key=lambda row:row[1][0],reverse=True):
            candidate = [messages[i] for i in order] if moved else messages
            if admit is not None and not admit(candidate):
                continue
            receipt={'previous_available':bool(paths),'witness_source':source,'eligible_layouts':len(paths),
                     'scanned_blocks':len(fresh),'matched_blocks':count,'matched_bytes':size,'moved_blocks':moved}
            return candidate,tuple(fresh[i] for i in order) if moved else fresh,receipt
        return None

    @staticmethod
    def _shared(old,final):
        count = size = 0
        for left,right in zip(old,final):
            if left != right:
                break
            count += 1
            size += right[2]
        return count,size

    @staticmethod
    def _layout(messages,fresh,old,allow_moves):
        order = list(range(len(fresh)))
        pos = 0
        # Visit only while the complete provider prefix matches. A fixed block
        # mismatch is a hard barrier; moving anything after it cannot help.
        while pos < min(len(old), len(fresh)):
            if fresh[pos] == old[pos]:
                pos += 1
                continue
            if not allow_moves:
                break
            if old[pos][1] == CATALOG:
                end=pos
                while end+1<len(fresh) and _complete_history_pair(messages[end],messages[end+1]):
                    end+=2
                if end>pos and end<len(fresh) and fresh[end]==old[pos]:
                    order[pos:end+1]=[end,*range(pos,end)]
                break
            if not fresh[pos][1] or fresh[pos][1]==CATALOG or not old[pos][1]:
                break
            end = pos
            while end < len(fresh) and fresh[end][1] and fresh[end][1]!=CATALOG and (fresh[end][1] in MENUS) == (fresh[pos][1] in MENUS):
                end += 1
            remaining = dict.fromkeys(range(pos, end))
            buckets = defaultdict(deque)
            for i in remaining:
                buckets[fresh[i]].append(i)
            matched = []
            for expected in old[pos:end]:
                candidates = buckets.get(expected)
                if not candidates:
                    break
                idx = candidates.popleft()
                matched.append(idx)
                del remaining[idx]
            if matched:
                order[pos:end] = [*matched, *remaining]
            break
        final = tuple(fresh[i] for i in order)
        shared,size = PrefixMatcher._shared(old,final)
        moved = sum(i != j for i, j in enumerate(order))
        return order,final,shared,size,moved

    def confirm(self, key, blocks, binding):
        # Store only hashes and lengths, never prompt text. Failed calls are
        # not useful evidence that a provider has seen a prefix.
        blocks=blocks[:MAX_BLOCKS]
        if not blocks:
            return
        with self._lock:
            if self._archive is not binding:
                return
            now=self._clock()
            for path,until in list(self._last.items()):
                if until<=now:
                    del self._last[path]
            path=(key,blocks)
            self._last[path]=now+self._ttl
            self._last.move_to_end(path)
            scoped=[p for p in self._last if p[0]==key]
            if len(scoped)>PER_SCOPE:
                del self._last[scoped[0]]
            if len(self._last) > MAX_LAYOUTS:
                self._last.popitem(last=False)
        if binding is not None:
            binding.save(key,blocks,self._ttl)

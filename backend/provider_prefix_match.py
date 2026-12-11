"""Reuse the order of unchanged, independent data blocks before model I/O."""
from collections import OrderedDict, defaultdict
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


def _exceptions(messages, prefix_added, can_read):
    """Index only exceptions. Never serialize evidence text or a denied locator."""
    rows = []
    for position, message in enumerate(messages, 1):
        if not isinstance(message, WireMessage):
            continue
        if prefix_added is not None and prefix_added(message):
            rows.append([position, 'prefix_added'])
        if message.get('role') != 'tool':
            continue
        source = message.source
        state = None
        if source.kind == 'source_revocation':
            state = 'unavailable'
        elif source.kind in {'tool_result', 'effect_receipt'} and source.reread:
            try:
                result = json.loads(message.get('content') or '{}')
            except (ValueError, TypeError):
                continue
            if isinstance(result, dict) and result.get('content_referenced') is True:
                state = 'read_by_reference' if can_read else 'unavailable'
        if state is not None:
            rows.append([position, state])
    if not rows:
        return None
    from src.application.context_wire_projection import project_message
    return project_message({'role': 'system', 'content': json.dumps({
        'information_block_exceptions': rows,
        'meaning': '1-based message positions. Unlisted evidence has its original scope. '
                   'prefix_added: authorized historical context; read_by_reference: read only if needed; '
                   'unavailable: participated in construction but is not current evidence.'
    }, separators=(',', ':'))})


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

    def finalize(self, messages, tools, view, budget, *, endpoint, model, options, context,
                 prefix_added=None, readable_tools=()):
        """The one provider layout boundary. Witnesses contain hashes, never source text."""
        from .prompt_metrics import fingerprint
        from src.application.context_token_estimator import estimate_bound_input
        def append_index(candidate, blocks):
            if context.get('stage') not in {'content_preparation', 'preparation_advisory'}:
                return candidate, blocks, None
            table = _exceptions(candidate, prefix_added, 'tool.result.read' in readable_tools
                                and options.get('tool_choice') != 'none')
            if table is None:
                return candidate, blocks, None
            indexed = [*candidate, table]
            counted = estimate_bound_input(indexed, tools)
            if counted.estimator != view['token_estimator'] or counted.estimated_input_tokens > budget:
                return candidate, blocks, None
            return indexed, (*blocks, _block(table)) if blocks is not None else None, counted

        def record(candidate, counted):
            view.update(payload_bytes=counted.payload_bytes,
                estimated_input_tokens=counted.estimated_input_tokens,token_estimate=counted.manifest(),
                payload_sha256=sha256(json.dumps(candidate,ensure_ascii=False,
                    separators=(',',':')).encode()).hexdigest())

        if endpoint is None:
            view['history_prefix_match'] = {'enabled':False,'reason':'unbound_provider_route'}
            messages, _, count = append_index(messages, None)
            if count is not None: record(messages, count)
            return messages, None
        key=self.scope_key(endpoint,model,tools,options,context)
        if key is None:
            view['history_prefix_match'] = {'enabled':False,'reason':'unbound_scope'}
            messages, _, count = append_index(messages, None)
            if count is not None: record(messages, count)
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
        needs_history = any(k for _,k,_ in fresh) or (stage in {'content_preparation','preparation_advisory'}
            and any(isinstance(m, WireMessage) and m.source.kind == 'source_revocation'
                    and isinstance(m.source.extra.get('withdrawn_prefix_bytes'), str) for m in messages))
        if binding is not None and needs_history:
            for remaining,blocks in binding.read(key,self._ttl):
                if remaining>0:
                    paths.setdefault(blocks,'archive')
        selected = self._arrange(messages, fresh, paths, admit=admissible)
        if selected is None:
            # Even unpermuted folded history failed admission. Keep original bytes and metadata.
            selected = self._arrange(original,tuple(map(_block,original)),paths,allow_moves=False)
        candidate, blocks, receipt = selected
        candidate, blocks, indexed_estimate = append_index(candidate, blocks)
        # Only use withdrawn text when this scope has already seen those exact
        # bytes and the status index fits in the same admitted request.
        if paths and stage in {'content_preparation','preparation_advisory'}:
            from copy import copy
            raw_candidate = list(candidate)
            changed = False
            for i, msg in enumerate(candidate):
                if not (isinstance(msg, WireMessage) and msg.source.kind == 'source_revocation'
                        and msg.get('role') == 'tool'):
                    continue
                old = msg.source.extra.get('withdrawn_prefix_bytes')
                if not isinstance(old, str):
                    continue
                alternate = copy(msg)
                alternate['content'] = old
                trial = _block(alternate)
                prefix = tuple(map(_block, raw_candidate[:i])) + (trial,)
                if any(path[:i+1] == prefix for path in paths):
                    raw_candidate[i] = alternate
                    changed = True
            if changed:
                if indexed_estimate is not None:
                    raw_candidate.pop()  # regenerate index over the selected layout
                trial_blocks = tuple(map(_block, raw_candidate))
                trial, trial_blocks, counted = append_index(raw_candidate, trial_blocks)
                if counted is not None:
                    size, count, witness = max((self._shared(path,trial_blocks)[1],
                        self._shared(path,trial_blocks)[0], source) for path,source in paths.items())
                    if size > receipt['matched_bytes']:
                        candidate, blocks, indexed_estimate = trial, trial_blocks, counted
                        receipt.update(matched_bytes=size, matched_blocks=count, witness_source=witness)
        if indexed_estimate is not None: estimate = indexed_estimate
        if estimate is not None:
            view['folded_history_menus'] = folded
            record(candidate, estimate)
        if rejected:
            receipt.update(layout_rejected_by_budget=True,budget_rejected_layouts=rejected)
        view['history_prefix_match'] = {'enabled':True,**receipt}
        return candidate, (key,blocks,binding)

    def _arrange(self, messages, fresh, paths, *, allow_moves=True, admit=None):
        # Rank whole admitted layouts by actual common wire bytes. The trie
        # shares the work and storage of common prefixes across live witnesses.
        if fresh in paths and (admit is None or admit(messages)):
            return messages, fresh, {'previous_available':True,'witness_source':paths[fresh],
                'eligible_layouts':len(paths),'scanned_blocks':len(fresh),'matched_blocks':len(fresh),
                'matched_bytes':sum(block[2] for block in fresh),'moved_blocks':0}
        ranked = {}
        identity = ()
        def propose(order, count, size, moved, source):
            score = (size,-moved)
            if order not in ranked or score > ranked[order][0]:
                ranked[order] = (score,count,size,moved,source)
        propose(identity,0,0,0,next(iter(paths.values()),None))
        for order, count, size, source in self._trie_candidates(messages, fresh, paths, allow_moves):
            moved = sum(i != j for i, j in enumerate(order))
            propose(order if moved else identity,count,size,moved,source)
        for order,(_,count,size,moved,source) in sorted(ranked.items(),key=lambda row:row[1][0],reverse=True):
            candidate = [messages[i] for i in order] if moved else messages
            if admit is not None and not admit(candidate):
                continue
            receipt={'previous_available':bool(paths),'witness_source':source,'eligible_layouts':len(paths),
                     'scanned_blocks':len(fresh),'matched_blocks':count,'matched_bytes':size,'moved_blocks':moved}
            return candidate,tuple(fresh[i] for i in order) if moved else fresh,receipt
        return None

    @staticmethod
    def _trie_candidates(messages, fresh, paths, allow_moves):
        # The only accepted matches start at the root (provider byte zero).
        # AC failure links would count a suffix as a prefix, so this uses
        # only AC's trie transitions and stops a branch at its first miss.
        children, witnesses = [{}], [None]
        for path, source in paths.items():
            node = 0
            for block in path:
                edge = children[node]
                if block not in edge:
                    edge[block] = len(children)
                    children.append({})
                    witnesses.append(source)
                node = edge[block]

        def movable(block):
            return block[1] and block[1] != CATALOG

        baseline = node = matched = 0
        for block in fresh:
            next_node = children[node].get(block)
            if next_node is None:
                break
            node = next_node
            baseline += block[2]
            matched += 1
        yield (), matched, baseline, witnesses[node]
        if not allow_moves or not paths or not any(kind for _,kind,_ in fresh):
            return

        # Every position belongs to at most one commutative run. Outside
        # those runs, call/result IDs, time and authority retain their order.
        runs = {}
        start = 0
        while start < len(fresh):
            kind = fresh[start][1]
            if not movable(fresh[start]):
                start += 1
                continue
            end = start + 1
            while end < len(fresh) and movable(fresh[end]) and (kind in MENUS) == (fresh[end][1] in MENUS):
                end += 1
            by_block = defaultdict(list)
            for pos in range(start, end):
                by_block[fresh[pos]].append(pos)
                runs[pos] = (end, by_block)
            start = end

        order = tuple(range(len(fresh)))
        stack = [(0, 0, 0, order)]
        while stack:
            node, pos, size, layout = stack.pop()
            if size and layout != order:
                yield layout, pos, size, witnesses[node]
            if pos == len(fresh):
                continue
            for block, next_node in children[node].items():
                index = layout[pos]
                if fresh[index] == block:
                    stack.append((next_node, pos + 1, size + block[2], layout))
                    continue
                if block[1] == CATALOG and layout[pos] == pos:
                    # Keep the existing proven exception: a static catalog
                    # can precede complete web history pairs, never tools.
                    end = pos
                    while end + 1 < len(fresh) and _complete_history_pair(messages[end], messages[end+1]):
                        end += 2
                    if end > pos and end < len(fresh) and fresh[end] == block:
                        shifted = (*layout[:pos], end, *layout[pos:end], *layout[end+1:])
                        stack.append((next_node, pos + 1, size + block[2], shifted))
                    continue
                run = runs.get(pos)
                if run is None:
                    continue
                end, by_block = run
                for j in range(pos + 1, end) if block in by_block else ():
                    if fresh[layout[j]] == block:
                        shifted = (*layout[:pos], layout[j], *layout[pos:j], *layout[j+1:])
                        stack.append((next_node, pos + 1, size + block[2], shifted))
                        break

    @staticmethod
    def _shared(old,final):
        count = size = 0
        for left,right in zip(old,final):
            if left != right:
                break
            count += 1
            size += right[2]
        return count,size

    def confirm(self, key, blocks, binding):
        # Store only hashes and lengths, never prompt text. Failed calls are
        # not useful evidence that a provider has seen a prefix.
        # Live requests retain their complete admitted path; bound only the disk hint.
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
            binding.save(key,blocks[:MAX_BLOCKS],self._ttl)

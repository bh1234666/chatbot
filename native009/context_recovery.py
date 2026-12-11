"""Versioned original-009 context recovery: verified batch archival, not truncation.

The durable logical checkpoint and original completion/effect owners are never
rewritten. Only an over-budget provider view may substitute an exact, rereadable
receipt projection for an old, fully verified complete tool batch.
"""
from __future__ import annotations

from copy import deepcopy
import functools
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import threading

ROOT = Path(__file__).resolve().parent
VERSION = 'native009.context-history.v3-prefix-plan'
PINS = {
    'backend/domain.py': '23b108af132253a1a635dbfa971220cbe5a3da70f5e5f6475cd9fb9f5d168e05',
    'src/application/context_reserve.py': '5347477074323a02342436e37481946a40ee4ec40ed9e8b3d6dc7c43144a1794',
    'backend/provider_prefix_match.py': '60a5bcf0e3308701d882b1c34bfee09bd77ee333fa64ed2beed05157fd339270',
    'backend/provider_history_fill.py': 'dccb9875491717cf4817d6fe18c7eab11c4068d542c855ae0dc77ba88b8588d4',
    'src/application/context_assembler.py': '30a25f375fc2c7bfd35b3e9a35f578487553d2712479d78eb1a75eab2118fc89',
    'src/application/context_wire_projection.py': '4e624e5b18dd2115751f16b7fb5e3eaeb763342eea5b1dff8f6ff00ea8607567',
}


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':'), allow_nan=False)


def stored_hash(value):
    # Match the unchanged Store.record_tool_exchange_compaction owner exactly.
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _same_call(current, stored, model_class):
    candidate = deepcopy(current)
    if not isinstance(stored, dict) or not isinstance(candidate, dict):
        return False
    cf, sf = candidate.get('function'), stored.get('function')
    if not isinstance(cf, dict) or not isinstance(sf, dict):
        return False
    if cf.get('name') not in {sf.get('name'), model_class._provider_tool_name(sf.get('name') or '')}:
        return False
    cf['name'] = sf.get('name')
    # Key ordering/whitespace in a JSON argument object do not change the call.
    for obj in (candidate, stored := deepcopy(stored)):
        value = obj.get('function', {}).get('arguments')
        if not isinstance(value, str):
            return False
        try:
            obj['function']['arguments'] = canonical(json.loads(value))
        except (ValueError, TypeError):
            return False
    return canonical(candidate) == canonical(stored)


def _unsafe_controls(value):
    if not isinstance(value, dict):
        return True
    for control in (value, value.get('content')):
        if not isinstance(control, dict):
            continue
        if str(control.get('side_effect_state') or '').upper() in {
                'UNKNOWN', 'PENDING', 'NOT_DISPATCHED', 'NOT_APPLIED'}:
            return True
        if any(control.get(key) for key in ('error', 'repair', 'suspend')):
            return True
    return False


class ContextRecovery:
    def __init__(self, original_prepare, original_read, model_class, archive_class, root, *, data_dir=None):
        self.original_prepare, self.original_read = original_prepare, original_read
        self.model_class, self.archive_class, self.root = model_class, archive_class, Path(root)
        self.data_dir = Path(data_dir) if data_dir is not None else self.root / "data"
        self.lock = threading.RLock()
        self.plans = {}
        self.archives = {}  # One original Store per app; no message/body cache.

    def archive_for(self, store):
        with self.lock:
            archive = self.archives.get(id(store))
            if archive is None:
                archive = self.archive_class(store, self.root, data_dir=self.data_dir)
                self.archives[id(store)] = archive
            elif archive.store is not store:
                raise RuntimeError('Context archive Store identity drift')
            return archive

    def plan_for(self, store):
        if __package__:
            from .context_prefix_plan import PlanStore
        else:
            from context_prefix_plan import PlanStore
        with self.lock:
            plan = self.plans.get(id(store))
            if plan is None:
                plan = PlanStore(store, self.root, data_dir=self.data_dir)
                self.plans[id(store)] = plan
            elif plan.store is not store:
                raise RuntimeError('Context prefix plan Store identity drift')
            return plan

    def read(self, reader, principal, handle_id, arguments, **kwargs):
        from backend.domain import DomainFault
        if isinstance(arguments,dict) and str(arguments.get('source_ref','')).startswith('context-prefix-plan:'):
            if kwargs.get('_projection_snapshot'):
                raise DomainFault(422,'TOOL_RESULT_QUERY_INVALID','validation','Not a fetched document')
            return self.plan_for(reader.store).read(principal,handle_id,arguments,
                                                    connection=kwargs.get('connection'))
        if not isinstance(arguments, dict) or not str(arguments.get('source_ref', '')).startswith('context-history:'):
            return self.original_read(reader, principal, handle_id, arguments, **kwargs)
        if kwargs.get('_projection_snapshot'):
            raise DomainFault(422, 'TOOL_RESULT_QUERY_INVALID', 'validation',
                              'Context history is not a fetched-document snapshot')
        chain = kwargs.get('_source_chain', ())
        if arguments.get('source_ref') in chain or len(chain) >= 32:
            raise DomainFault(404, 'TOOL_RESULT_SOURCE_NOT_FOUND', 'not_found',
                              'Recursive context history source is unavailable')
        return self.archive_for(reader.store).read(principal, handle_id, arguments,
                                                  connection=kwargs.get('connection'))

    def verified_projection(self, batch, projector):
        """Only the existing task's persisted successful call/result facts qualify."""
        from backend.domain import DomainFault, Store
        from backend.tool_result_reader import ToolResultReader
        from src.application.context_sources import source_from_message
        assistant = batch[0]
        if (set(assistant) - {'role', 'content', 'reasoning_content', 'tool_calls', '_context_source'}
                or not isinstance(assistant.get('reasoning_content', ''), (str, type(None)))):
            return None  # Signed/encrypted/otherwise opaque provider state stays intact.
        store, principal, handle = projector.reader.store, projector.principal, projector.handle_id
        projections = []
        with store.connect() as tx:
            tx.execute('BEGIN')
            if tx.execute('SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=?',
                          (handle, principal.owner_scope)).fetchone() is None:
                return None
            for call, message in zip(assistant['tool_calls'], batch[1:]):
                source = source_from_message(message)
                if (source.kind not in {'effect_receipt', 'tool_result'}
                        or source.source_type != 'untrusted_data'
                        or source.source_ref != 'operation:' + handle + ':tool:' + call['id']):
                    return None
                try:
                    content = json.loads(message.get('content', ''))
                    reread = content.get('complete_result') if isinstance(content, dict) else None
                    args = reread.get('arguments') if isinstance(reread, dict) else None
                    ref = args.get('source_ref') if isinstance(args, dict) else None
                    if (not isinstance(source.reread, dict) or source.reread != reread
                            or reread.get('tool_id') != 'tool.result.read'
                            or not isinstance(ref, str) or not ref.startswith('context-compaction:')):
                        return None
                    row = tx.execute('SELECT call_json,result_json,projection_json FROM context_compactions '
                        'WHERE compaction_id=? AND handle_id=? AND owner_scope=?',
                        (ref.partition(':')[2], handle, principal.owner_scope)).fetchone()
                    if row is None:
                        return None
                    persisted_call, result, projection = map(json.loads, row)
                    pair_hash = hashlib.sha256(json.dumps({'call': persisted_call, 'result': result},
                        ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
                    if (not _same_call(call, persisted_call, self.model_class)
                            or projection.get('call_sha256') != stored_hash(persisted_call)
                            or projection.get('result_sha256') != stored_hash(result)
                            or projection.get('source_pair_hash') != pair_hash
                            or projection.get('tool_call_id') != call['id']
                            or projection.get('tool_result_call_id') != call['id']
                            or (result.get('call_id') or result.get('tool_call_id')) != call['id']
                            or projection.get('call_result_atomic') is not True
                            or args.get('expected_sha256') != stored_hash(result)
                            or result.get('status') != 'ok' or _unsafe_controls(result)
                            or _unsafe_controls(content)):
                        return None
                    receipts = result.get('receipts')
                    if (not isinstance(receipts, list) or not receipts
                            or any(not isinstance(r, dict) or r.get('outcome') not in
                                   {'success', 'completed', 'observed'} for r in receipts)):
                        return None
                    public = Store._model_tool_view(result, projection.get('tool_id') or '')
                    for control in ('status', 'receipts', 'side_effect_state', 'workspace_cas', 'execution_id'):
                        if ((control in public) != (control in content)
                                or canonical(public.get(control)) != canonical(content.get(control))):
                            return None
                    # Reuse original reader admission, hash and revocation checks.
                    query = {'source_ref': ref, 'expected_sha256': args['expected_sha256'], 'max_chars': 1}
                    observed = self.original_read(ToolResultReader(store), principal, handle,
                                                 query, connection=tx)
                    if ((observed.get('content') or {}).get('valid_for_action') is False
                            or (observed.get('content') or {}).get('source_revocation')):
                        return None
                    item = {'tool_call_id': call['id'], 'tool_id': projection.get('tool_id'),
                            'call_sha256': projection['call_sha256'], 'result_sha256': projection['result_sha256'],
                            'status': public['status'], 'receipts': deepcopy(public['receipts']),
                            'complete_result': deepcopy(reread)}
                    for key in ('side_effect_state', 'execution_id', 'workspace_cas'):
                        if key in public:
                            item[key] = deepcopy(public[key])
                    if projection.get('artifact_refs'):
                        item['artifact_refs'] = deepcopy(projection['artifact_refs'])
                    projections.append(item)
                except (ValueError, TypeError, KeyError, DomainFault):
                    return None
        return projections

    @staticmethod
    def _units(messages):
        from backend.provider_history_fill import web_pair
        units, cursor = [], 0
        while cursor < len(messages):
            start = cursor; cursor += 1
            if messages[start].get('role') == 'assistant' and messages[start].get('tool_calls'):
                while cursor < len(messages) and messages[cursor].get('role') == 'tool':
                    cursor += 1
            elif cursor<len(messages) and web_pair(messages[start],messages[cursor]):
                cursor+=1
            units.append(messages[start:cursor])
        return units

    @staticmethod
    def _compact_batch(batch, entries, ref, digest, handle):
        from backend.tool_result_reader import result_read_call
        from src.application.context_sources import sourced_message
        compact = {'schema': VERSION, 'history_archived': True,
            'meaning': 'Exact prior completed tool observations; not new execution or goal completion.',
            'full_batch': result_read_call(ref, digest), 'observations': entries}
        text = batch[0].get('content')
        if isinstance(text, str) and text and len(text.encode()) <= 4096:
            compact['assistant_visible_content'] = text
        return [sourced_message({'role': 'system', 'content': canonical(compact)},
            kind='archived_tool_exchange', source_ref='operation:' + handle + ':history:' + digest,
            trust='verified_receipt', required=True, reread=compact['full_batch'])]

    def _replay_selected(self, messages, projector, *, allow_cold_omit=False):
        from src.application.context_wire_projection import restore_logical_messages
        archive = self.archive_for(projector.reader.store)
        selected = archive.selected(projector.principal, projector.handle_id)
        if not selected:
            return messages, []
        units = self._units(restore_logical_messages(messages))
        last_batch = next((i for i in reversed(range(len(units))) if units[i][0].get('tool_calls')), None)
        recent_batches = {i for i,unit in enumerate(units) if unit[0].get('tool_calls')}
        recent_batches = set(sorted(recent_batches)[-8:])
        indexed = set()
        if allow_cold_omit and getattr(projector.reader.store,'context_history_rag',None) is not None:
            # Only successfully indexed, still-active sources can retire from
            # the provider view. The original evidence/checkpoint stays intact.
            with projector.reader.store.connect() as tx:
                rows = tx.execute("""SELECT b.source_ref FROM context_history_rag_bindings b
                    JOIN retrieval_sources s ON s.owner_scope=b.owner_scope AND s.source_id=b.source_id
                    WHERE b.owner_scope=? AND b.handle_id=? AND b.status='READY' AND s.status='active'
                    AND s.deployment_id=? AND s.domain_id='tool_log'
                    AND s.visible_watermark=s.source_version AND s.content_hash=b.sha256
                    AND EXISTS(SELECT 1 FROM retrieval_chunks c JOIN retrieval_indexes i
                        ON i.deployment_id=c.deployment_id AND i.owner_scope=c.owner_scope
                        AND i.domain_id=c.domain_id AND i.index_id=c.index_id AND i.generation=c.generation
                        WHERE c.owner_scope=s.owner_scope AND c.source_id=s.source_id
                        AND c.deployment_id=s.deployment_id AND c.domain_id=s.domain_id
                        AND c.source_version=s.source_version
                        AND c.status='active' AND i.active=1 AND i.status='ready')""",
                    (projector.principal.owner_scope,projector.handle_id,
                     projector.reader.store.deployment_id)).fetchall()
                indexed = {row[0] for row in rows}
        replayed = []
        for index, batch in enumerate(units):
            if index == last_batch or not batch[0].get('tool_calls'):
                continue
            digest = hashlib.sha256(canonical(batch).encode()).hexdigest()
            if digest not in selected:
                continue
            # Revalidate the original owner facts and current reader admission;
            # a persistent selection cannot preserve stale/revoked authority.
            entries = self.verified_projection(batch, projector)
            if entries is None:
                continue
            ref, observed = archive.archive(projector.principal, projector.handle_id, batch)
            if observed != digest:
                raise RuntimeError('Selected history archive identity drift')
            units[index] = self._compact_batch(batch, entries, ref, digest, projector.handle_id)
            if index not in recent_batches and ref in indexed:
                units[index][0]['_context_source']['required'] = False
            replayed.append({'source_ref': ref, 'sha256': digest, 'tool_calls': len(entries)})
        return [message for unit in units for message in unit], replayed


    @staticmethod
    def _has_malformed_arguments(batch):
        for call in batch[0].get('tool_calls') or []:
            if not isinstance(call,dict) or not isinstance(call.get('function'),dict):
                return True
            args = (call.get('function') or {}).get('arguments')
            if not isinstance(args, str):
                return True
            try:
                json.loads(args)
            except (TypeError, ValueError):
                return True
        return False

    def _failed_batch_data(self, batch, projector):
        """Retain a verified undispatched malformed exchange as opaque data.

        Never repair/trust/execute its argument text. Exact failed owner facts
        and full raw model output stay readable, including the latest batch.
        """
        from backend.domain import DomainFault, Store
        from backend.tool_result_reader import ToolResultReader, result_read_call
        from src.application.context_sources import sourced_message, source_from_message
        assistant = batch[0]
        calls = assistant.get('tool_calls')
        if (not isinstance(calls, list) or not calls or len(batch) != len(calls) + 1
                or set(assistant) - {'role','content','reasoning_content','tool_calls','_context_source'}
                or not isinstance(assistant.get('reasoning_content', ''), (str, type(None)))):
            return None
        ids = [c.get('id') for c in calls if isinstance(c, dict)]
        if (len(ids) != len(calls) or any(not isinstance(i,str) or not i for i in ids)
                or len(ids) != len(set(ids))
                or ids != [m.get('tool_call_id') for m in batch[1:]]
                or any(m.get('role') != 'tool' for m in batch[1:])):
            return None
        store, principal, handle = projector.reader.store, projector.principal, projector.handle_id
        observations = []
        with store.connect() as tx:
            tx.execute('BEGIN')
            if tx.execute('SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=?',
                          (handle, principal.owner_scope)).fetchone() is None:
                return None
            # A failed public envelope cannot override a pending/uncertain
            # execution owner. The operation must first reconcile such facts.
            if tx.execute("SELECT 1 FROM tool_executions WHERE handle_id=? AND owner_scope=? "
                          "AND status IN ('INTENT','DISPATCHED','LOST','UNKNOWN') LIMIT 1",
                          (handle, principal.owner_scope)).fetchone() is not None:
                return None
            for call, message in zip(calls, batch[1:]):
                source = source_from_message(message)
                if (source.kind not in {'tool_result','effect_receipt'}
                        or source.source_type != 'untrusted_data'
                        or source.source_ref != 'operation:' + handle + ':tool:' + call['id']):
                    return None
                try:
                    content = json.loads(message.get('content') or '')
                    reread = content.get('complete_result') if isinstance(content,dict) else None
                    args = reread.get('arguments') if isinstance(reread,dict) else None
                    ref = args.get('source_ref') if isinstance(args,dict) else None
                    if (source.reread != reread or not isinstance(reread,dict)
                            or reread.get('tool_id') != 'tool.result.read'
                            or not isinstance(ref,str) or not ref.startswith('context-compaction:')):
                        return None
                    row = tx.execute('SELECT call_json,result_json,projection_json FROM context_compactions '
                        'WHERE compaction_id=? AND handle_id=? AND owner_scope=?',
                        (ref.partition(':')[2],handle,principal.owner_scope)).fetchone()
                    if row is None:
                        return None
                    persisted_call,result,projection = map(json.loads,row)
                    if any(not isinstance(v,dict) for v in (persisted_call,result,projection)):
                        return None
                    # Only the wire alias may differ; opaque argument strings
                    # must match exactly, not by reparsing or normalization.
                    candidate = deepcopy(call)
                    cf,sf = candidate.get('function'),persisted_call.get('function')
                    if (not isinstance(cf,dict) or not isinstance(sf,dict)
                            or cf.get('name') not in {sf.get('name'),self.model_class._provider_tool_name(sf.get('name') or '')}):
                        return None
                    cf['name'] = sf.get('name')
                    pair_hash = hashlib.sha256(json.dumps({'call':persisted_call,'result':result},
                        ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
                    if (canonical(candidate) != canonical(persisted_call)
                            or projection.get('call_sha256') != stored_hash(persisted_call)
                            or projection.get('result_sha256') != stored_hash(result)
                            or projection.get('source_pair_hash') != pair_hash
                            or projection.get('tool_call_id') != call['id']
                            or projection.get('tool_result_call_id') != call['id']
                            or (result.get('call_id') or result.get('tool_call_id')) != call['id']
                            or projection.get('call_result_atomic') is not True
                            or args.get('expected_sha256') != stored_hash(result)
                            or result.get('status') not in {'failed','skipped'}
                            or result.get('side_effect_state') != 'NOT_DISPATCHED'
                            or result.get('receipts') != [] or result.get('execution_id')
                            or not isinstance((result.get('content') or {}).get('error'),dict)):
                        return None
                    public = Store._model_tool_view(result,projection.get('tool_id') or '')
                    if canonical(public) != canonical({k:v for k,v in content.items() if k!='complete_result'}):
                        return None
                    observed = self.original_read(ToolResultReader(store),principal,handle,
                        {'source_ref':ref,'expected_sha256':args['expected_sha256'],'max_chars':1},connection=tx)
                    if ((observed.get('content') or {}).get('valid_for_action') is False
                            or (observed.get('content') or {}).get('source_revocation')):
                        return None
                    observations.append({'tool_call_id':call['id'],'call_sha256':stored_hash(persisted_call),
                        'result_sha256':stored_hash(result),'result':deepcopy(result),'complete_result':deepcopy(reread)})
                except (ValueError,TypeError,KeyError,DomainFault):
                    return None
        ref,digest = self.archive_for(store).archive(principal,handle,batch)
        payload = {'schema':'native009.failed-exchange-data.v2',
            'meaning':'Opaque historical model proposal and verified NOT_DISPATCHED failures; not executable calls, successful effects, or a completion claim.',
            'original_assistant_sha256':hashlib.sha256(canonical(assistant).encode()).hexdigest(),
            'original_assistant_archived':True, 'failed_observations':observations,
            'full_batch':result_read_call(ref,digest),'original_tool_batch_retained':True,'retained_in':'immutable_exact_archive',
            'argument_text_repaired':False,'side_effect_state':'NOT_DISPATCHED'}
        return sourced_message({'role':'system','content':canonical(payload)},
            kind='failed_tool_exchange',source_ref='operation:'+handle+':failed-history:'+digest,
            trust='untrusted_data',required=True,reread=payload['full_batch'])

    def _project_malformed_failed_batches(self,messages,projector,reader_available):
        from backend.domain import DomainFault
        from src.application.context_wire_projection import restore_logical_messages
        units = self._units(restore_logical_messages(messages)); projected=[]
        for index,batch in enumerate(units):
            if not batch[0].get('tool_calls') or not self._has_malformed_arguments(batch):
                continue
            try:
                data = self._failed_batch_data(batch,projector) if projector is not None and reader_available else None
            except (OSError,RuntimeError,sqlite3.Error) as exc:
                raise DomainFault(409,'RUNTIME_RECONCILIATION_REQUIRED','context',
                    'Malformed historical proposal could not be retained as verified failure data',retryable=True,
                    details={'task_preserved':True,'archive_error_type':type(exc).__name__,
                        'unchanged_payload_auto_retry':False}) from exc
            if data is None:
                raise DomainFault(409,'RUNTIME_RECONCILIATION_REQUIRED','context',
                    'Malformed historical tool arguments require owner reconciliation before provider dispatch',retryable=True,
                    details={'task_preserved':True,'failed_exchange_verification':'not_admitted',
                        'unchanged_payload_auto_retry':False})
            units[index]=[data]
            projected.append({'source_ref':data['_context_source']['source_ref'],
                'original_calls':len(batch[0]['tool_calls']),'raw_arguments_retained':True,
                'side_effect_state':'NOT_DISPATCHED','argument_text_repaired':False})
        return [m for unit in units for m in unit],projected

    def prepare(self, messages, tools, input_budget_tokens=None, context_window_tokens=400000,
                *, callable_tool_ids=None):
        from backend.domain import DomainFault
        from backend.tool_result_reader import document_delivery_projector
        from src.application.context_assembler import current_prefix_plan
        projector = document_delivery_projector.get()
        names = {str((t.get('function') or {}).get('name')) for t in (tools or [])}
        can_read = ('tool.result.read' in set(callable_tool_ids) if callable_tool_ids is not None
            else bool(names & {'tool.result.read', self.model_class._provider_tool_name('tool.result.read')}))
        owner = self.plan_for(projector.reader.store) if projector is not None and can_read else None
        plan = owner.load(projector.principal,projector.handle_id) if owner is not None else None
        token = current_prefix_plan.set(plan)
        try:
            prepared,manifest = self._prepare_unplanned(messages,tools,input_budget_tokens,
                context_window_tokens,callable_tool_ids=callable_tool_ids)
            if owner is not None:
                decisions = plan.pop('__pending__',{})
                if decisions:
                    try: owner.save(projector.principal,projector.handle_id,decisions)
                    except (OSError,RuntimeError,sqlite3.Error) as exc:
                        raise DomainFault(409,'RUNTIME_RECONCILIATION_REQUIRED','context',
                            'Exact history provider plan could not be persisted',retryable=True,
                            details={'task_preserved':True,'archive_error_type':type(exc).__name__}) from exc
                if decisions or plan:
                    manifest['prefix_plan'] = {'persistent':True,'new_decisions':len(decisions),
                        'logical_checkpoint_unchanged':True,'policy':'tail-first-with-headroom'}
                bridge = getattr(projector.reader.store,'context_history_rag',None)
                if bridge is not None:
                    try:
                        cold = self._archive_cold_batch(messages,projector,bridge)
                        if cold: manifest['cold_history_archive'] = cold
                    except Exception as exc:
                        projector.reader.store.runtime_event(projector.handle_id,
                            'context_history.cold_enqueue_failed',projector.principal.principal_id,
                            {'error_type':type(exc).__name__,'error_code':getattr(exc,'code',None)})
            return prepared,manifest
        finally:
            current_prefix_plan.reset(token)

    def _archive_cold_batch(self, messages, projector, bridge):
        from src.application.context_wire_projection import restore_logical_messages
        units = self._units(restore_logical_messages(messages))
        batches = [u for u in units if u[0].get('tool_calls') and len(u)>1]
        if len(batches) <= 8: return None
        known = bridge.known_source_refs(projector.principal,projector.handle_id)
        for batch in batches[:-8]:
            digest = hashlib.sha256(canonical(batch).encode()).hexdigest()
            ref = 'context-history:'+digest
            if ref in known: continue
            # Reconcile original successful owner receipts before cold indexing.
            # No new facts or new effects are inferred from saved model prose.
            if self.verified_projection(batch,projector) is None: continue
            ref,digest = self.archive_for(projector.reader.store).archive(
                projector.principal,projector.handle_id,batch)
            result = bridge.archive(projector.principal.owner_scope,projector.handle_id,ref,canonical(batch))
            return {'source_ref':ref,'index_state':result['index_state'],
                'provider_view_changed':False,'recent_batches_retained':8,'queued_this_round':1}
        return None

    def _proactive_archive(self, messages, tools, options, projector, baseline):
        from backend.domain import DomainFault
        from src.application.context_assembler import current_prefix_plan
        from src.application.context_wire_projection import restore_logical_messages
        prepared,manifest = baseline
        hard = manifest['input_budget_tokens']
        if manifest['estimated_input_tokens'] <= hard * 9 // 10:
            return baseline
        target = hard * 3 // 4
        units = self._units(restore_logical_messages(messages))
        last_batch = next((i for i in reversed(range(len(units))) if units[i][0].get('tool_calls')),None)
        archived = []
        for index in reversed(range(len(units))):
            batch = units[index]
            if index in {last_batch,len(units)-1} or not batch[0].get('tool_calls'):
                continue
            entries = self.verified_projection(batch,projector)
            if entries is None: continue
            archive = self.archive_for(projector.reader.store)
            ref,digest = archive.archive(projector.principal,projector.handle_id,batch)
            compact = self._compact_batch(batch,entries,ref,digest,projector.handle_id)
            if len(canonical(compact).encode()) >= len(canonical(batch).encode()): continue
            candidate = [m for i,u in enumerate(units) for m in (compact if i==index else u)]
            plan = current_prefix_plan.get()
            prior = deepcopy(plan)
            def restore_trial():
                if plan is not None:
                    plan.clear();plan.update(prior)
            try:
                next_prepared,next_manifest = self.original_prepare(candidate,tools,**options)
            except DomainFault as exc:
                restore_trial()
                if exc.code != 'MODEL_PAYLOAD_BUDGET_EXCEEDED': raise
                continue
            if next_manifest['estimated_input_tokens'] >= manifest['estimated_input_tokens']:
                restore_trial();continue
            units[index] = compact
            prepared,manifest = next_prepared,next_manifest
            archived.append({'source_ref':ref,'sha256':digest,'tool_calls':len(entries)})
            if manifest['estimated_input_tokens'] <= target: break
        if archived:
            self.archive_for(projector.reader.store).select(projector.principal,projector.handle_id,
                [item['sha256'] for item in archived])
            manifest['history_compacted'] = True
            manifest['proactive_tail_archive'] = {'archived_batches':archived,
                'target_tokens':target,'checkpoint_unchanged':True,'summary_claims':False}
        return prepared,manifest

    def _prepare_unplanned(self, messages, tools, input_budget_tokens=None, context_window_tokens=400000,
                *, callable_tool_ids=None):
        from backend.domain import DomainFault
        from backend.tool_result_reader import document_delivery_projector
        from src.application.context_sources import source_from_message
        from src.application.context_wire_projection import restore_logical_messages
        options = dict(input_budget_tokens=input_budget_tokens, context_window_tokens=context_window_tokens,
                       callable_tool_ids=callable_tool_ids)
        projector = document_delivery_projector.get()
        names = {str((t.get('function') or {}).get('name')) for t in (tools or [])}
        reader_available = ('tool.result.read' in set(callable_tool_ids) if callable_tool_ids is not None
            else bool(names & {'tool.result.read', self.model_class._provider_tool_name('tool.result.read')}))
        replayed = []
        if projector is not None and reader_available and (self.data_dir/'context-history.sqlite').exists():
            try:
                memory_available = ('memory.retrieve' in set(callable_tool_ids)
                    if callable_tool_ids is not None else bool(names & {'memory.retrieve',
                        self.model_class._provider_tool_name('memory.retrieve')}))
                messages, replayed = self._replay_selected(messages, projector,
                    allow_cold_omit=memory_available)
            except (OSError, RuntimeError, sqlite3.Error) as exc:
                raise DomainFault(409, 'RUNTIME_RECONCILIATION_REQUIRED', 'context',
                    'Selected exact context archive is unavailable; original checkpoint is preserved',
                    retryable=True, details={'archive_error_type':type(exc).__name__, 'task_preserved':True}) from exc
        messages, failed_data = self._project_malformed_failed_batches(messages, projector, reader_available)
        try:
            prepared, manifest = self.original_prepare(messages, tools, **options)
            if projector is not None and reader_available:
                prepared,manifest = self._proactive_archive(messages,tools,options,projector,(prepared,manifest))
            if failed_data:
                manifest['failed_exchange_data_projection'] = failed_data
            if replayed:
                manifest.update(history_compacted=True, context_history_recovery={'version':VERSION,
                    'archived_batches':replayed, 'replayed_selections':len(replayed),
                    'checkpoint_unchanged':True, 'latest_tool_batch_retained':True, 'summary_claims':False})
            return prepared, manifest
        except DomainFault as original_error:
            if original_error.code != 'MODEL_PAYLOAD_BUDGET_EXCEEDED':
                raise
            if projector is None or not reader_available:
                raise
            logical = restore_logical_messages(messages)
            units = self._units(logical)
            last_batch = next((i for i in reversed(range(len(units))) if units[i][0].get('tool_calls')), None)
            # Keep the original latest user even when a later receipt is projected as data/user.
            last_user = next((i for i in reversed(range(len(units))) if any(m.get('role') == 'user' for m in units[i])), None)
            if last_user is not None:
                for message in units[last_user]:
                    if message.get('role') == 'user':
                        marker = source_from_message(message).marker();marker['required'] = True
                        message['_context_source'] = marker
            candidates = sorted((i for i, unit in enumerate(units) if i != last_batch
                and i != len(units)-1 and unit[0].get('role') == 'assistant' and unit[0].get('tool_calls')),
                reverse=True)
            archived = []; failure = original_error
            for index in candidates:
                batch = units[index]
                try:
                    entries = self.verified_projection(batch, projector)
                    if entries is None:
                        continue
                    ref, digest = self.archive_for(projector.reader.store).archive(
                        projector.principal, projector.handle_id, batch)
                except (DomainFault, OSError, RuntimeError, sqlite3.Error) as exc:
                    raise DomainFault(409, 'RUNTIME_RECONCILIATION_REQUIRED', 'context',
                        'Exact context archive is unavailable; original checkpoint is preserved',
                        retryable=True, details={'original_error_code': original_error.code,
                            'archive_error_type': type(exc).__name__, 'task_preserved': True}) from exc
                units[index] = self._compact_batch(batch, entries, ref, digest, projector.handle_id)
                archived.append({'source_ref': ref, 'sha256': digest, 'tool_calls': len(entries)})
                candidate = [message for unit in units for message in unit]
                try:
                    prepared, manifest = self.original_prepare(candidate, tools, **options)
                    prepared,manifest = self._proactive_archive(candidate,tools,options,projector,(prepared,manifest))
                    self.archive_for(projector.reader.store).select(projector.principal,
                        projector.handle_id, [item['sha256'] for item in archived])
                    if failed_data:
                        manifest['failed_exchange_data_projection'] = failed_data
                    manifest.update(context_history_recovery={'version': VERSION,
                        'original_estimated_input_tokens': (original_error.details or {}).get('estimated_input_tokens'),
                        'archived_batches': [*replayed, *archived], 'replayed_selections': len(replayed), 'checkpoint_unchanged': True,
                        'latest_tool_batch_retained': True, 'summary_claims': False})
                    return prepared, manifest
                except DomainFault as exc:
                    if exc.code != 'MODEL_PAYLOAD_BUDGET_EXCEEDED':
                        raise
                    failure = exc
                except (OSError, RuntimeError, sqlite3.Error) as exc:
                    raise DomainFault(409, 'RUNTIME_RECONCILIATION_REQUIRED', 'context',
                        'Exact context selection could not be persisted; original checkpoint is preserved',
                        retryable=True, details={'archive_error_type':type(exc).__name__,
                            'task_preserved':True}) from exc
            # Use the original non-spinning reconciliation path. Unknown/current
            # evidence is never discarded just to make another identical retry.
            raise DomainFault(409, 'RUNTIME_RECONCILIATION_REQUIRED', 'context',
                'Required context still exceeds capacity after verified history archival; rebuild is required',
                retryable=True, details={**(failure.details or {}), 'original_error_code': original_error.code,
                    'context_history_recovery': VERSION, 'archived_batches': archived,
                    'unchanged_payload_auto_retry': False, 'task_preserved': True}) from original_error


def install(root=ROOT, *, source_root=None, data_dir=None):
    from backend.domain import ModelAdapter
    from backend.tool_result_reader import ToolResultReader
    if getattr(ModelAdapter, '_native009_context_recovery', None):
        return ModelAdapter._native009_context_recovery
    root = Path(root)
    source_root = Path(source_root) if source_root is not None else root / 'vendor'
    for name, expected in PINS.items():
        if hashlib.sha256((source_root/name).read_bytes()).hexdigest() != expected:
            raise RuntimeError('Context recovery source identity mismatch: ' + name)
    spec = importlib.util.spec_from_file_location('native009_history_archive', root/'context-repair/history_archive.py')
    module = importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    owner = ContextRecovery(ModelAdapter._prepare_provider_messages, ToolResultReader.read,
                            ModelAdapter, module.HistoryArchive, root, data_dir=data_dir)
    @functools.wraps(ToolResultReader.read)
    def read(reader, principal, handle_id, arguments, **kwargs):
        return owner.read(reader, principal, handle_id, arguments, **kwargs)
    ModelAdapter._prepare_provider_messages = staticmethod(owner.prepare)
    ToolResultReader.read = read
    metadata = {'version': VERSION, 'exact_history_archive': True,
                'irreducible_context_uses_original_reconciliation': True, 'source_pins': PINS}
    ModelAdapter._native009_context_recovery = metadata
    return metadata

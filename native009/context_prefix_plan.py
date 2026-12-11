"""Task-scoped durable provider-view decisions and exact original-unit reads.

This store owns persistence only. The assembler must recheck current required
units, tool-reader admission and source revocation before replaying a decision.
Logical checkpoints and execution/effect facts are never rewritten here.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat

from backend.domain import DomainFault


PREFIX = 'context-prefix-plan:'
HEX = re.compile(r'[a-f0-9]{64}\Z')


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':'), allow_nan=False)


def unit_digest(unit):
    return hashlib.sha256(canonical(unit).encode('utf-8')).hexdigest()


def _public(value):
    if isinstance(value, dict):
        return {k: _public(v) for k, v in value.items() if not k.startswith('_')}
    if isinstance(value, list):
        return [_public(v) for v in value]
    return value


class PlanStore:
    def __init__(self, store, root, *, data_dir=None):
        self.store = store
        self.root = Path(root).resolve(strict=True)
        data = Path(data_dir) if data_dir is not None else self.root / 'data'
        if not data.exists():
            data.mkdir(mode=0o700)
        if data.is_symlink() or data.resolve(strict=True) != data or not data.is_dir():
            raise RuntimeError('Context prefix plan requires the canonical deployment data directory')
        self.path = data / 'context-prefix-plan.sqlite'
        if self.path.exists() or self.path.is_symlink():
            self._check_file()
        try:
            descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                                 | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        except FileExistsError:
            self._check_file()
        else:
            os.close(descriptor)
        self._check_file()
        with self._db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=FULL')
            db.execute('''CREATE TABLE IF NOT EXISTS context_prefix_decisions(
                owner_scope TEXT NOT NULL, handle_id TEXT NOT NULL,
                unit_sha256 TEXT NOT NULL, unit_json TEXT NOT NULL,
                decision_json TEXT NOT NULL,
                PRIMARY KEY(owner_scope,handle_id,unit_sha256)
            ) WITHOUT ROWID''')
            db.execute('''CREATE TABLE IF NOT EXISTS context_prefix_calls(
                owner_scope TEXT NOT NULL, handle_id TEXT NOT NULL,
                block_sha256 TEXT NOT NULL, locator_json TEXT NOT NULL,
                PRIMARY KEY(owner_scope,handle_id,block_sha256)
            ) WITHOUT ROWID''')

    def _check_file(self):
        value = self.path.lstat()
        if self.path.is_symlink() or not stat.S_ISREG(value.st_mode):
            raise RuntimeError('Context prefix plan must be a regular deployment-owned file')

    @contextmanager
    def _db(self, *, readonly=False):
        self._check_file()
        db = sqlite3.connect(self.path.as_uri() + ('?mode=ro' if readonly else '?mode=rw'),
                             uri=True, timeout=20)
        try:
            yield db
            if not readonly:
                db.commit()
        except BaseException:
            if not readonly:
                db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def _task(self, principal, handle_id, *, connection=None):
        scope = getattr(principal, 'owner_scope', None)
        if not isinstance(scope, str) or not scope or not isinstance(handle_id, str) or not handle_id:
            self._invalid()
        borrowed = connection is not None
        if borrowed and not connection.in_transaction:
            self._invalid()
        with (nullcontext(connection) if borrowed else self.store.connect()) as tx:
            if not borrowed:
                tx.execute('BEGIN')
            if tx.execute('SELECT 1 FROM operations WHERE handle_id=? AND owner_scope=?',
                          (handle_id, scope)).fetchone() is None:
                self._missing()
            yield scope

    @staticmethod
    def _unit(unit):
        if isinstance(unit, dict):
            call, result = unit.get('call'), unit.get('result')
            if (set(unit) != {'schema', 'call', 'result'} or unit['schema'] != 'tool-call-context.v1'
                    or not isinstance(call, dict) or not isinstance(result, dict)
                    or not isinstance(call.get('id'), str) or not call['id']
                    or result.get('role') != 'tool' or result.get('tool_call_id') != call['id']):
                PlanStore._invalid()
            try:
                return canonical(unit)
            except (TypeError, ValueError, OverflowError):
                PlanStore._invalid()
        if (not isinstance(unit, list) or not unit
                or any(not isinstance(m, dict) for m in unit)):
            PlanStore._invalid()
        first = unit[0]
        if first.get('role') not in {'system', 'developer', 'user', 'assistant'}:
            PlanStore._invalid()
        calls = first.get('tool_calls')
        if calls:
            if (first.get('role') != 'assistant' or not isinstance(calls, list)
                    or any(not isinstance(c, dict) for c in calls)):
                PlanStore._invalid()
            ids = [c.get('id') for c in calls]
            if (any(not isinstance(i, str) or not i for i in ids)
                    or len(ids) != len(set(ids))
                    or ids != [m.get('tool_call_id') for m in unit[1:]]
                    or any(m.get('role') != 'tool' for m in unit[1:])):
                PlanStore._invalid()
        elif len(unit) != 1:
            from backend.provider_history_fill import web_pair
            if len(unit)!=2 or not web_pair(*unit):PlanStore._invalid()
        try:
            return canonical(unit)
        except (TypeError, ValueError, OverflowError):
            PlanStore._invalid()

    @classmethod
    def _decision(cls, decision, unit):
        if not isinstance(decision, dict):
            cls._invalid()
        kind = decision.get('kind')
        if isinstance(unit, dict):
            content = decision.get('content')
            if (kind != 'call_reference' or set(decision) - {'kind', 'unit', 'content'}
                    or not isinstance(content, str) or not content):
                cls._invalid()
            return {'kind': kind, 'content': content}
        if kind == 'omit':
            if set(decision) - {'kind', 'unit'}:
                cls._invalid()
            return {'kind': 'omit'}
        if kind != 'reference' or set(decision) - {'kind', 'unit', 'contents'}:
            cls._invalid()
        contents = decision.get('contents')
        if not isinstance(contents, dict) or not contents:
            cls._invalid()
        result = {}
        for index, content in contents.items():
            if (not isinstance(index, str) or not index.isascii() or not index.isdigit()
                    or str(int(index)) != index or int(index) >= len(unit)
                    or unit[int(index)].get('role') != 'tool' or not isinstance(content, str)):
                cls._invalid()
            result[index] = content
        return {'kind': kind, 'contents': result}

    def load(self, principal, handle_id):
        """Return small decisions only; never load large originals into every turn."""
        with self._task(principal, handle_id) as scope, self._db(readonly=True) as db:
            rows = db.execute('SELECT unit_sha256,decision_json FROM context_prefix_decisions '
                              'WHERE owner_scope=? AND handle_id=? ORDER BY unit_sha256',
                              (scope, handle_id)).fetchall()
            calls = db.execute('SELECT block_sha256,locator_json FROM context_prefix_calls '
                               'WHERE owner_scope=? AND handle_id=? ORDER BY block_sha256',
                               (scope, handle_id)).fetchall()
        result = {}
        for digest, text in rows:
            if not isinstance(digest, str) or HEX.fullmatch(digest) is None:
                self._changed()
            try:
                value = json.loads(text)
                if (not isinstance(value, dict) or canonical(value) != text
                        or value.get('kind') not in {'omit', 'reference'}):
                    self._changed()
            except (ValueError, TypeError):
                self._changed()
            result[digest] = value
        for digest, content in calls:
            if HEX.fullmatch(digest) is None or digest in result or not content:
                self._changed()
            result[digest] = {'kind': 'call_reference', 'content': content}
        return result

    def save(self, principal, handle_id, decisions):
        """Persist admitted selections atomically; existing reference indices freeze.

        Every submitted decision carries its exact original ``unit`` and is
        keyed by ``unit_digest(unit)``. Reference contents may only grow by new
        indices; conflicting existing projections are never silently replaced.
        """
        if not isinstance(decisions, dict):
            self._invalid()
        admitted = []
        for digest, decision in decisions.items():
            if not isinstance(digest, str) or HEX.fullmatch(digest) is None:
                self._invalid()
            if not isinstance(decision, dict) or 'unit' not in decision:
                self._invalid()
            unit = decision['unit']
            text = self._unit(unit)
            if not secrets.compare_digest(hashlib.sha256(text.encode('utf-8')).hexdigest(), digest):
                self._changed()
            selection = self._decision(decision, unit)
            admitted.append((digest, text, selection))
        newly_selected = []
        with self._task(principal, handle_id) as scope, self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            for digest, unit_text, incoming in admitted:
                if incoming['kind'] == 'call_reference':
                    # The raw call and result already belong to the checkpoint
                    # and compaction owners. Persist only the exact projection.
                    row = db.execute('SELECT locator_json FROM context_prefix_calls WHERE '
                        'owner_scope=? AND handle_id=? AND block_sha256=?', (scope, handle_id, digest)).fetchone()
                    if row is None:
                        db.execute('INSERT INTO context_prefix_calls VALUES(?,?,?,?)',
                                   (scope, handle_id, digest, incoming['content']))
                    elif row[0] != incoming['content']:
                        self._changed()
                    continue
                row = db.execute('SELECT unit_json,decision_json FROM context_prefix_decisions '
                                 'WHERE owner_scope=? AND handle_id=? AND unit_sha256=?',
                                 (scope, handle_id, digest)).fetchone()
                merged = incoming
                if row is None:
                    newly_selected.append((digest,unit_text))
                if row is not None:
                    if row[0] != unit_text:
                        self._changed()
                    try:
                        existing = self._decision(json.loads(row[1]), json.loads(unit_text))
                    except (ValueError, TypeError):
                        self._changed()
                    if existing['kind'] == 'omit' and incoming['kind'] != 'omit':
                        self._changed()
                    if existing['kind'] == incoming['kind'] == 'reference':
                        prior = existing['contents']
                        if any(k in prior and prior[k] != v for k, v in incoming['contents'].items()):
                            self._changed()
                        merged = {'kind': 'reference', 'contents': {**prior, **incoming['contents']}}
                db.execute('INSERT INTO context_prefix_decisions VALUES(?,?,?,?,?) '
                           'ON CONFLICT(owner_scope,handle_id,unit_sha256) DO UPDATE SET '
                           'decision_json=excluded.decision_json',
                           (scope, handle_id, digest, unit_text, canonical(merged)))

        # Original cold selection is committed before indexing is queued. Index
        # failure cannot undo evidence or make the provider view over budget.
        bridge = getattr(self.store,'context_history_rag',None)
        if bridge is not None:
            for digest,text in newly_selected:
                try:
                    bridge.archive(principal.owner_scope,handle_id,'context-prefix-plan:'+digest,text)
                except Exception as exc:
                    self.store.runtime_event(handle_id,'context_history.index_enqueue_failed',principal.principal_id,
                        {'error_type':type(exc).__name__,'error_code':getattr(exc,'code',None),'source_ref':'context-prefix-plan:'+digest})

    def read(self, principal, handle_id, arguments, *, connection=None):
        allowed = {'source_ref', 'expected_sha256', 'offset', 'max_chars', 'view'}
        if not isinstance(arguments, dict) or set(arguments) - allowed:
            self._invalid()
        source = arguments.get('source_ref')
        expected = arguments.get('expected_sha256')
        offset, size = arguments.get('offset', 0), arguments.get('max_chars', 12000)
        if (not isinstance(source, str) or not source.startswith(PREFIX)
                or HEX.fullmatch(source[len(PREFIX):]) is None
                or not isinstance(expected, str) or HEX.fullmatch(expected) is None
                or type(offset) is not int or not 0 <= offset <= 2**63 - 1
                or type(size) is not int or not 1 <= size <= 12000
                or arguments.get('view', 'tool_result_json') != 'tool_result_json'):
            self._invalid()
        digest = source[len(PREFIX):]
        with self._task(principal, handle_id, connection=connection) as scope, self._db(readonly=True) as db:
            row = db.execute('SELECT unit_json FROM context_prefix_decisions WHERE '
                             'owner_scope=? AND handle_id=? AND unit_sha256=?',
                             (scope, handle_id, digest)).fetchone()
            if row is None:
                self._missing()
            text = row[0]
            actual = hashlib.sha256(text.encode('utf-8')).hexdigest()
            if not secrets.compare_digest(actual, digest) or not secrets.compare_digest(actual, expected):
                self._changed()
            try:
                unit = json.loads(text)
                if self._unit(unit) != text:
                    self._changed()
            except (ValueError, TypeError):
                self._changed()
        public = canonical({'messages': _public(unit)})
        end = min(offset + size, len(public))
        next_call = ({'tool_id': 'tool.result.read', 'arguments': {
            'source_ref': source, 'expected_sha256': actual, 'offset': end, 'max_chars': size}}
            if end < len(public) else None)
        return {'status': 'ok', 'content': {
            'source_ref': source, 'source_sha256': actual,
            'source_status': 'archived_context_unit', 'format': 'context_prefix_plan_json',
            'trust': 'tool_output_untrusted_data',
            'evidence_status': 'read_of_archived_context_not_new_execution',
            'hash_scope': 'complete_private_canonical_unit',
            'text_scope': 'public_unit_projection_without_private_keys',
            'public_projection_sha256': hashlib.sha256(public.encode('utf-8')).hexdigest(),
            'text': public[offset:end], 'offset': offset, 'total_chars': len(public),
            'has_more': next_call is not None, 'next_call': next_call}}

    @staticmethod
    def _invalid():
        raise DomainFault(422, 'TOOL_RESULT_QUERY_INVALID', 'validation', 'Invalid context prefix plan query')

    @staticmethod
    def _missing():
        raise DomainFault(404, 'TOOL_RESULT_SOURCE_NOT_FOUND', 'not_found', 'Context prefix plan is unavailable in this task')

    @staticmethod
    def _changed():
        raise DomainFault(409, 'TOOL_RESULT_HASH_MISMATCH', 'conflict', 'Context prefix plan no longer matches its admitted evidence')

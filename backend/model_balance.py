"""Provider balance admission shared by adapters, persisted by the existing Store.

Explicit upstream balance evidence blocks account admission until the existing
readiness probe succeeds. Unfinished work keeps its original recovery owner.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from urllib.parse import urlsplit

CODE = 'MODEL_BALANCE_EXHAUSTED'
ACCOUNT_PREFIX = 'model-balance-account:'
ABANDONED_PREFIX = 'model-balance-abandoned:'
PROBE_SECONDS = 60.0


def confirmed(http_status, provider_error):
    if http_status not in {400, 402, 403, 429} or not isinstance(provider_error, dict):
        return False
    identifiers = {str(provider_error.get(k) or '').casefold() for k in ('code', 'type')}
    if identifiers & {'insufficient_balance', 'balance_not_enough', 'credit_balance_too_low',
                      'insufficient_credits', 'balance_exhausted'}:
        return True
    message = str(provider_error.get('message') or '').casefold()
    return any(text in message for text in ('insufficient balance', 'insufficient account balance',
        'credit balance is too low', 'insufficient credits', '余额不足', '余额已耗尽'))


def fault(details):
    from .domain import DomainFault
    return DomainFault(503, CODE, 'dependency',
        'Model account balance is exhausted; waiting for account recovery',
        retryable=True, details={**details, 'automatic_recovery': True})


def retry_delay(details, *, now=None):
    """Wait for the original account probe; never spin the execution owner."""
    import math
    now = time.time() if now is None else now
    due = (details or {}).get('next_probe_at_unix')
    if not isinstance(due, (int, float)) or isinstance(due, bool) or not math.isfinite(due):
        due = now + PROBE_SECONDS
    return max(PROBE_SECONDS, due - now)


def is_abandoned(connection, handle_id):
    return bool(handle_id and connection.execute(
        'SELECT 1 FROM metadata WHERE key=?', (ABANDONED_PREFIX + handle_id,)).fetchone())


def account_key(config):
    parsed = urlsplit(str(config.get('base_url') or ''))
    # Same provider account across text/vision models and URL paths. Never store a credential.
    origin = (parsed.scheme.casefold(), (parsed.hostname or '').casefold(), parsed.port)
    credential = os.environ.get(str(config.get('api_key_env') or 'AFV2_MODEL_API_KEY'), '')
    return hashlib.sha256(json.dumps([origin, credential], separators=(',', ':')).encode()).hexdigest()


class BalanceGuard:
    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self.wake_probe = None
        self._aliases = {}
        with store.connect() as db:
            self._accounts = {row[0][len(ACCOUNT_PREFIX):]: json.loads(row[1]) for row in
                db.execute('SELECT key,value FROM metadata WHERE key LIKE ?', (ACCOUNT_PREFIX + '%',))}

    def bind_launch_proxy(self, configs, stable_id):
        """Original private proxy may receive a different loopback port on restart."""
        stable = hashlib.sha256(('owned-launch-proxy:' + stable_id).encode()).hexdigest()
        with self._lock:
            for config in configs:
                if urlsplit(str(config.get('base_url') or '')).hostname not in {'localhost', '127.0.0.1', '::1'}:
                    raise ValueError('A launch proxy account alias requires a local endpoint')
                self._aliases[account_key(config)] = stable

    def _key(self, config):
        key = account_key(config)
        return self._aliases.get(key, key)

    def state(self, config):
        with self._lock:
            return dict(self._accounts.get(self._key(config)) or {})

    def check(self, config):
        state = self.state(config)
        if state.get('blocked'):
            raise fault({**state['evidence'], 'account_key': self._key(config),
                'balance_generation': state['generation'], 'shared_account_block': True,
                'next_probe_at_unix': state['next_probe_at']})

    def admit(self, config, *, probe=False):
        key = self._key(config)
        with self._lock:
            state = self._accounts.get(key) or {}
            generation = state.get('generation')
            if state.get('blocked'):
                if not probe or time.time() < state['next_probe_at']:
                    raise fault({**state['evidence'], 'account_key': key,
                        'balance_generation': generation, 'shared_account_block': True,
                        'next_probe_at_unix': state['next_probe_at']})
                # Reserve one probe. Other callers cannot use the probe as a bypass.
                state['next_probe_at'] = time.time() + PROBE_SECONDS
            return {'account_key': key, 'generation': generation, 'probe': probe}

    def exhausted(self, token, details):
        key = token['account_key']
        # All mutations use Store -> guard lock order; ordinary admission never writes.
        with self.store._write_lock, self._lock, self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            state = self._accounts.get(key) or {}
            if not state.get('blocked'):
                state = {'blocked': True, 'generation': uuid.uuid4().hex,
                    'failed_at': time.time(), 'next_probe_at': time.time() + PROBE_SECONDS,
                    'evidence': details}
                self.store._append_event(db, 'model-account:' + key, 'model.balance_exhausted',
                    'system:model', {'account_key': key, **state})
            elif token['probe']:
                state = {**state, 'next_probe_at': time.time() + PROBE_SECONDS}
            db.execute('INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)',
                (ACCOUNT_PREFIX + key, json.dumps(state)))
            db.commit()
            self._accounts[key] = state
        if self.wake_probe is not None and not token['probe']:
            try:
                self.wake_probe()
            except RuntimeError:
                pass  # A draining app loop cannot replace the persisted balance fault.
        return fault({**details, 'account_key': key, 'balance_generation': state['generation'],
            'next_probe_at_unix': state['next_probe_at']})

    def succeeded(self, token):
        key = token['account_key']
        if not token['probe']:
            with self._lock:
                state = self._accounts.get(key) or {}
                if state.get('blocked') or (state.get('generation') and state['generation'] != token['generation']):
                    raise fault({**state['evidence'], 'account_key': key,
                        'balance_generation': state['generation'], 'late_result_discarded': True})
            return
        with self.store._write_lock, self._lock, self.store.connect() as db:
            state = self._accounts.get(key) or {}
            if not state.get('blocked') or state['generation'] != token['generation']:
                return  # A success that predates this failure cannot reopen the account.
            ready = {**state, 'blocked': False, 'recovered_at': time.time()}
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)',
                (ACCOUNT_PREFIX + key, json.dumps(ready)))
            self.store._append_event(db, 'model-account:' + key, 'model.balance_recovered',
                'system:model-probe', {'account_key': key, 'generation': state['generation']})
            db.commit()
            self._accounts[key] = ready


def for_store(store):
    with store._write_lock:
        guard = getattr(store, '_model_balance_guard', None)
        if guard is None:
            guard = store._model_balance_guard = BalanceGuard(store)
        return guard


def settle_recorded_failures(runtime):
    """Observe legacy balance failures before the original recovery owners run.

    Legacy generic HTTP errors with missing provider evidence are not guessed.
    Do not create permanent abandonments or revive historical tombstones.
    """
    with runtime.store.connect() as db:
        rows = db.execute("SELECT o.handle_id,o.owner_scope,o.error_json,p.model_observability_json "
            'FROM operations o LEFT JOIN qq_patrol_decisions p ON p.handle_id=o.handle_id '
            'AND p.owner_scope=o.owner_scope '
            "WHERE o.status IN ('accepted','queued','running','waiting','partial') AND "
            "(o.error_json LIKE '%MODEL_%' OR p.model_observability_json LIKE '%MODEL_%')").fetchall()
    observed = []
    for row in rows:
        candidates = [json.loads(row['error_json'] or '{}'),
            json.loads(row['model_observability_json'] or '{}').get('error') or {}]
        for error in candidates:
            evidence = error.get('details') or {}
            if confirmed(evidence.get('http_status'), evidence.get('provider_error')):
                observed.append(row['handle_id'])
                break
    return {'settled': [], 'count': 0, 'observed': observed,
        'rule': 'preserve_work_for_original_recovery_owner'}

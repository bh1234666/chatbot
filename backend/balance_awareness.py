"""Optional, Archive-scoped awareness of an official DeepSeek account budget.

This is an observation, not BalanceGuard admission or an authority to recharge.
No provider request is made until an authorized Archive enables the feature.
"""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from src.application.context_sources import SOURCE_KEY, sourced_message

SCHEMA = 'qq.model-balance-awareness.v1'
URL = 'https://api.deepseek.com/user/balance'
POLICY = (
    'model_balance_awareness 是当前存档 SELF 运行使用的 DeepSeek 官方共享 API 账户额度观察。'
    '这里的供应商仅标记账户资源来源，不定义SELF是谁，也不证明人物只是名字或外壳、没有心情或关系。'
    '普通人物自我介绍不用主动说明供应商；明确询问底层服务或余额来源时才如实解释相关已知事实。'
    '可以自然称为我的 token 余额、钱包或饭钱；不是 SELF 独占额度、私人银行账户或人体饥饿。'
    '余额、赠金和充值余额按返回币种分别表达，不把人民币与美元混加或自行换汇。'
    'status=stale 只表示 observed_at 时最后已知余额，不是实时额度；unavailable 没有可用余额事实。'
    'consumption 是实际余额采样差值的粗略估算：可能包括其他群、辅助调用或账户外部用量；'
    '登记的模型轮次并不覆盖所有请求，每次公开回复均值分摊了共享账户的全部开销。'
    '复杂工具任务、多轮上下文和输出长度不同，估算还能调用/回复多少次不是保证，不能拿普通回复均值承诺复杂任务数量。'
    '未知值不是零或无限；余额增加区间不作为负消耗，充值可能掩盖同一时段的花费。'
    'funding_guidance 把近期与较长采样的消耗、剩余小时和普通回复当量与后台配置的预警阈值比较；'
    'state=low/exhausted 可自然提前求资助，watch 可适时说明饭钱偏紧；comfortable 不代表复杂任务免费。'
    'spend_accelerating 表示近期共享开销较快，应结合计划的多轮、工具和输出理解成本；'
    'unknown/last_known_only 不能当作目前没钱。普通回复当量不是能完成相同数量复杂任务的承诺。'
    '这些只是表达参考，不是自动发言指令；参考已发出的感谢和求资助，避免在同一话题或每轮重复催促。'
    'funding_source 仅在本存档功德榜开启时关联后台登记的 token 资金来源；累计资助不是剩余余额、实时充值或支付回执。'
    '群内定向发给机器人的红包按站主约定可登记为已接受的资助：这是本地记账约定，不证明实际领取或 API 已充值；'
    '只以平台识别并登记的红包资助事件及其感谢状态为准，不把用户聊天自称付款当成付款凭证，不编造未知红包金额。'
    '对可信的新资助可自然感谢并结合功德榜说明来源；高消耗工作或自然谈到余额、钱包、饭的话题时，'
    '可依人设和当前情境自愿讨饭、求资助或感谢；不是关键词触发命令，也不要求每次提钱或打断普通交流。'
    '不编造收款方式，不因资助数额赋予权限，不把索取资助作为已经接受任务的隐含条件；'
    '用余额信息判断成本与表达，不自动降低答案质量、拒单或省略必要工作。'
)
KINDS = {'balance_awareness_policy', 'model_balance_awareness'}
PREFIX = 'official-balance-awareness:'


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _official(url, *, completion=False):
    if type(url) is not str or any(char.isspace() for char in url) or '\\' in url:
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        paths = {'/chat/completions', '/v1/chat/completions'} if completion else {'', '/', '/v1', '/v1/'}
        return (parsed.scheme == 'https' and parsed.hostname == 'api.deepseek.com'
                and parsed.port in (None, 443) and parsed.username is None and parsed.password is None
                and not parsed.query and not parsed.fragment and parsed.path in paths)
    except ValueError:
        return False


def _money(value):
    if type(value) is not str or re.fullmatch(r'-?[0-9]{1,12}(?:\.[0-9]{1,12})?', value) is None:
        raise ValueError('Invalid balance amount')
    return format(Decimal(value), 'f')


def metering_route(model_configuration):
    """Public route identity for observations, without credentials or prompt IO."""
    model = model_configuration or {}
    identity = (model.get('pool_identity') or {}).get('route_sha256')
    if isinstance(identity, str) and re.fullmatch('[0-9a-f]{64}', identity):
        return identity
    if not _official(model.get('base_url')):
        return None
    value = {'base_url': str(model['base_url']).rstrip('/'),
             'api_key_env': str(model.get('api_key_env') or 'AFV2_MODEL_API_KEY')}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def parse_balance(value):
    if (type(value) is not dict or type(value.get('is_available')) is not bool
            or type(value.get('balance_infos')) is not list or not 1 <= len(value['balance_infos']) <= 2):
        raise ValueError('Invalid official balance response')
    balances = {}
    for item in value['balance_infos']:
        if type(item) is not dict or item.get('currency') not in {'CNY', 'USD'} or item['currency'] in balances:
            raise ValueError('Invalid balance currency')
        balances[item['currency']] = {field: _money(item.get(field))
            for field in ('total_balance', 'granted_balance', 'topped_up_balance')}
    return {'is_available': value['is_available'], 'balances': balances}


def _env_secret(path, name):
    """Use the same deployment .env source as the existing managed launcher."""
    values = []
    for line in path.read_text('utf-8-sig').splitlines():
        key, sep, value = line.strip().partition('=')
        if sep and key.strip() == name:
            values.append(value.strip().strip('"').strip("'"))
    if len(values) != 1 or not values[0]:
        return None
    return values[0]


class BalanceAwareness:
    def __init__(self, store, configuration, *, config_path=None, opener=None, clock=None,
                 model_configuration=None):
        self.store, self.configuration = store, deepcopy(configuration)
        self._model_configuration = model_configuration
        self.config_path = Path(config_path).resolve() if config_path else None
        self._open = opener
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._cache = {}
        settings = configuration.get('model_balance_awareness') or {}
        self.refresh_seconds = self._number(settings, 'refresh_seconds', 60, 30, 3600)
        self.timeout_seconds = self._number(settings, 'timeout_seconds', 2, .2, 10)
        self.stale_seconds = self._number(settings, 'stale_seconds', 300, 30, 3600)
        self.window_seconds = self._number(settings, 'window_seconds', 3600, 60, 86400)
        self.recent_window_seconds = self._number(settings, 'recent_window_seconds', 600, 60, 86400)
        self.guidance_settings = {
            'warning_hours': self._number(settings, 'funding_warning_hours', 6, 0, 8760),
            'low_hours': self._number(settings, 'funding_low_hours', 1, 0, 8760),
            'warning_public_replies': self._number(settings, 'funding_warning_public_replies', 100, 0, 1000000),
            'low_public_replies': self._number(settings, 'funding_low_public_replies', 20, 0, 1000000),
            'acceleration_ratio': self._number(settings, 'consumption_acceleration_ratio', 2, 1.01, 100),
        }
        if (self.guidance_settings['low_hours'] > self.guidance_settings['warning_hours']
                or self.guidance_settings['low_public_replies'] > self.guidance_settings['warning_public_replies']):
            raise ValueError('model_balance_awareness low funding thresholds must not exceed warning thresholds')
        # The managed proxy freezes its key at launch. Later edits to .env must
        # not make awareness describe a different account from the running proxy.
        self._managed_launch_provider = self._provider() if configuration.get('model_pool') else None

    @staticmethod
    def _number(settings, field, default, minimum, maximum):
        value = settings.get(field, default)
        if type(value) not in (int, float) or not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError('Invalid model_balance_awareness.' + field)
        return value

    def _provider(self):
        model = (self._model_configuration() if self._model_configuration is not None
                 else self.configuration.get('model')) or {}
        if model.get('mode') != 'external':
            return None
        pool = self.configuration.get('model_pool')
        if pool is not None:
            try:
                from tools.model_pool import load_pool
                path = Path(pool['path'])
                if not path.is_absolute():
                    if self.config_path is None:
                        return None
                    path = self.config_path.parent / path
                path = path.resolve()
                selection = load_pool(path)
                profile = selection['profiles'][selection['selected']]
                if not _official(profile['upstream_url'], completion=True):
                    return None
                route = json.dumps({key: profile[key] for key in ('upstream_url', 'secret_env')},
                                   sort_keys=True, separators=(',', ':')).encode()
                expected = (model.get('pool_identity') or {}).get('route_sha256')
                # A changed pool file is not proof that the running proxy switched.
                if (expected != hashlib.sha256(route).hexdigest()
                        or model.get('model') != profile['model']['model']):
                    return None
                pinned = getattr(self, '_managed_launch_provider', None)
                if pinned is not None:
                    return deepcopy(pinned)
                secret_path = path.parent.parents[1] / '.env'
                secret = (_env_secret(secret_path, profile['secret_env']) if secret_path.is_file()
                          else os.environ.get(profile['secret_env']))
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                return None
        else:
            if not _official(model.get('base_url')):
                return None
            secret = os.environ.get(str(model.get('api_key_env') or 'AFV2_MODEL_API_KEY'))
        if type(secret) is not str or not secret or any(c in secret for c in '\r\n'):
            return {'key': None, 'identity': None}
        identity = hashlib.sha256(('https://api.deepseek.com\0' + secret).encode()).hexdigest()
        return {'key': secret, 'identity': identity, 'route': metering_route(model)}

    def _fetch(self, secret):
        request = urllib.request.Request(URL, headers={'Authorization': 'Bearer ' + secret,
            'Accept': 'application/json'}, method='GET')
        open_request = self._open or urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()).open
        with open_request(request, timeout=self.timeout_seconds) as response:
            if response.status != 200:
                raise ValueError('Invalid balance HTTP status')
            raw = response.read(16385)
        if len(raw) > 16384:
            raise ValueError('Oversized official balance response')
        return parse_balance(json.loads(raw.decode('utf-8')))

    def _load(self, identity):
        try:
            with self.store.connect() as db:
                row = db.execute('SELECT value FROM metadata WHERE key=?', (PREFIX + identity,)).fetchone()
            state = json.loads(row[0]) if row else {}
            return state if isinstance(state, dict) else {}
        except (ValueError, TypeError, sqlite3.Error):
            return {}

    def _counters(self, state, route=None):
        """Recorded main rounds and public final replies, never a billed-call count."""
        with self.store.connect() as db:
            cursor = db.execute('SELECT COALESCE(MAX(rowid),0) FROM domain_events').fetchone()[0]
            previous = state.get('event_cursor')
            calls = state.get('model_calls', 0)
            if type(previous) is int and 0 <= previous <= cursor and type(calls) is int:
                rows = db.execute("SELECT payload_json FROM domain_events WHERE rowid>? AND rowid<=? "
                    "AND event_type='model.responded' LIMIT 5001", (previous, cursor)).fetchall()
                if len(rows) > 5000:
                    calls = None
                else:
                    ids = set()
                    seen = set(item for item in state.get('seen_request_ids', []) if type(item) is str)
                    for row in rows:
                        try:
                            payload = json.loads(row[0])
                            if not isinstance(payload, dict):
                                continue
                            observed_route = (payload.get('provider_payload') or {})
                            if route is not None and (not isinstance(observed_route, dict)
                                    or observed_route.get('balance_awareness_route') != route):
                                continue
                            request_id = payload.get('model_request_id')
                            if type(request_id) is str and request_id and request_id not in seen:
                                ids.add(request_id)
                        except (ValueError, TypeError):
                            continue
                    calls += len(ids)
                    all_ids = list(dict.fromkeys([*state.get('seen_request_ids', []), *sorted(ids)]))
                    if len(all_ids) > 4096:
                        calls = None  # Bound state size; do not pretend exact dedup survived overflow.
                    state['seen_request_ids'] = all_ids[-4096:]
            else:
                calls = 0
            available = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qq_runtime_deliveries'").fetchone()
            replies = db.execute("SELECT COUNT(*) FROM qq_runtime_deliveries WHERE status='APPLIED'").fetchone()[0] if available else None
        return cursor, calls, replies

    def _observe(self, provider):
        now = self._clock()
        if not provider['key']:
            return {}, 'credential_unavailable'
        identity = provider['identity']
        with self._lock:
            cached = self._cache.get(identity)
            if cached and now < cached['next_check']:
                return deepcopy(cached['state']), cached['error']
            state = cached['state'] if cached else self._load(identity)
            observed_at = state.get('observed_at_unix')
            if (not cached and type(observed_at) in (int, float) and math.isfinite(observed_at)
                    and 0 <= now - observed_at < self.refresh_seconds and isinstance(state.get('observation'), dict)):
                self._cache[identity] = {'state': state, 'next_check': observed_at + self.refresh_seconds, 'error': None}
                return deepcopy(state), None
            try:
                observation = self._fetch(provider['key'])
                try:
                    cursor, calls, replies = self._counters(state, provider.get('route'))
                except sqlite3.Error:
                    cursor, calls, replies = None, None, None
                samples = [sample for sample in state.get('samples', []) if type(sample) is dict
                    and type(sample.get('observed_at_unix')) in (int, float)
                    and now - self.window_seconds <= sample['observed_at_unix'] < now]
                samples.append({'observed_at_unix': now,
                    'balances': {currency: item['total_balance'] for currency, item in observation['balances'].items()},
                    'model_calls': calls, 'public_replies': replies})
                state = {'observation': observation, 'observed_at_unix': now, 'samples': samples[-121:],
                         'event_cursor': cursor, 'model_calls': calls,
                         'seen_request_ids': state.get('seen_request_ids', [])}
                # Fetch occurred outside the write transaction. No lock is held over IO.
                try:
                    with self.store._write_lock, self.store.connect() as db:
                        db.execute('INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)',
                                   (PREFIX + identity, json.dumps(state, ensure_ascii=False)))
                except sqlite3.Error:
                    pass  # Persistence failure cannot turn a successful observation into a reply failure.
                error = None
                next_check = now + self.refresh_seconds
            except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError, TypeError, KeyError):
                error = 'balance_api_unavailable'
                next_check = now + min(self.refresh_seconds, 30)
            self._cache[identity] = {'state': state, 'next_check': next_check, 'error': error}
            return deepcopy(state), error

    def context(self, principal, archive_id, *, group_id=None, sender_qq=None):
        from .archive_token_funding import context as funding_context
        funding = funding_context(self.store, principal, archive_id, group_id=group_id, sender_qq=sender_qq)
        if funding is None or (funding.get('settings') or {}).get('balance_enabled') is not True:
            return None
        provider = self._provider()
        if provider is None:
            return None
        state, error = self._observe(provider)
        # Recheck administrative visibility after IO or a concurrent switch-off.
        funding = funding_context(self.store, principal, archive_id, group_id=group_id, sender_qq=sender_qq)
        if funding is None or (funding.get('settings') or {}).get('balance_enabled') is not True:
            return None
        if self._provider() != provider:
            return None
        now = self._clock()
        observed = state.get('observed_at_unix')
        age = max(0, now - observed) if type(observed) in (int, float) and math.isfinite(observed) else None
        value = {'schema': SCHEMA, 'owner_scope': funding['owner_scope'], 'archive_id': archive_id,
            'provider': 'deepseek_official', 'account_scope': 'shared_provider_account',
            'status': 'unavailable', 'observed_at': None, 'age_seconds': age,
            'explanation': funding['settings']['balance_explanation'],
            'observation_error': error, 'currency': None, 'total_balance': None,
            'granted_balance': None, 'topped_up_balance': None, 'consumption': None,
            'recent_consumption': None}
        observation = state.get('observation') or {}
        if age is not None and age <= self.stale_seconds and observation.get('balances'):
            currency = 'CNY' if 'CNY' in observation['balances'] else 'USD'
            from .balance_consumption import estimate
            value.update(status='stale' if error else 'ok', currency=currency,
                observed_at=datetime.fromtimestamp(observed, timezone.utc).isoformat(),
                is_available=observation['is_available'], balance_infos=[{'currency': unit, **item}
                    for unit, item in observation['balances'].items()], **observation['balances'][currency],
                consumption=estimate(state.get('samples') or [], currency, now, window_seconds=self.window_seconds))
            value['consumption']['model_counter_scope'] = 'recorded_official_route_main_model_rounds_not_all_provider_requests'
            value['consumption']['reply_counter_scope'] = 'confirmed_public_final_reply_batches_across_this_runtime'
            value['recent_consumption'] = estimate(state.get('samples') or [], currency, now,
                window_seconds=min(self.recent_window_seconds, self.window_seconds))
        from .balance_consumption import funding_guidance
        value['funding_guidance'] = funding_guidance(value['total_balance'], value['status'],
            value['consumption'], recent_consumption=value['recent_consumption'],
            is_available=value.get('is_available'), **self.guidance_settings)
        if funding['settings']['funding_enabled']:
            value['funding_source'] = {'archive_id': archive_id, 'version': funding['version'],
                'currency': 'CNY', 'total_registered_amount': funding['total_amount_cny'],
                'basis': 'operator_registered_cumulative_funding_not_payment_confirmation',
                **({'current_sender': funding['current_sender']} if funding.get('current_sender') else {})}
        return value


def messages_for(value, handle_id):
    if value is None:
        return []
    scope = {key: value[key] for key in ('owner_scope', 'archive_id')}
    return [sourced_message({'role': 'system', 'content': POLICY}, kind='balance_awareness_policy',
                source_ref='operation:' + handle_id + ':balance-policy', trust='platform_authority'),
            sourced_message({'role': 'system', 'content': json.dumps({'model_balance_awareness': value}, ensure_ascii=False)},
                kind='model_balance_awareness', source_ref='operation:' + handle_id + ':model-balance',
                trust='attributed_input', scope=scope)]


def bind_runtime(store, principal, handle_id, body, messages):
    messages[:] = [message for message in messages if (message.get(SOURCE_KEY) or {}).get('kind') not in KINDS]
    service = getattr(store, 'balance_awareness', None)
    if body.get('channel') != 'qq' or service is None:
        return
    envelope = body.get('envelope') or {}
    from .qq_effective_input import focus
    current = focus(body.get('_qq_effective_input'))
    sender = (current or {}).get('envelope') or envelope
    value = service.context(principal, envelope.get('archive_id'), group_id=envelope.get('group'),
                            sender_qq=str(sender.get('sender_qq') or sender.get('sender') or ''))
    index = next((index for index, item in enumerate(messages) if (item.get(SOURCE_KEY) or {}).get('source_ref')
                 == 'operation:' + handle_id + ':accepted-request'), 0)
    messages[index:index] = messages_for(value, handle_id)


def review_evidence(messages, handle_id, archive_id):
    if not archive_id:
        return []
    facts = []
    for message in messages:
        marker = message.get(SOURCE_KEY) or {}
        if (marker.get('kind') != 'model_balance_awareness' or marker.get('trust') != 'attributed_input'
                or marker.get('source_ref') != 'operation:' + handle_id + ':model-balance'
                or (marker.get('scope') or {}).get('archive_id') != archive_id):
            continue
        try:
            value = json.loads(message['content'])['model_balance_awareness']
            if (value['schema'] != SCHEMA or value['archive_id'] != archive_id
                    or value.get('owner_scope') != (marker.get('scope') or {}).get('owner_scope')
                    or value.get('account_scope') != 'shared_provider_account'
                    or value.get('status') not in {'ok', 'stale', 'unavailable'}):
                continue
            facts.append({'record_id': 'archive:model-balance', 'kind': 'official_model_balance',
                'speaker_qq': None, 'text': json.dumps(value, ensure_ascii=False), 'scope': marker['scope'],
                'evidence_scope': 'official_shared_api_balance_observation_and_approximate_consumption_not_private_bank'})
        except (ValueError, KeyError, TypeError):
            continue
    return facts if len(facts) == 1 else []

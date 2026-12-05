"""Operator-maintained token funding, isolated by Archive and identified by QQ."""
import json
import re
from decimal import Decimal

from .domain import DomainFault, scope_contains, utc_now
from src.application.context_sources import SOURCE_KEY, sourced_message

SCHEMA = 'qq.archive-token-funding.v1'
DEFAULT_BALANCE_EXPLANATION = (
    '余额是当前 SELF 运行所用的 DeepSeek 官方 API 账号共享预算，不是你的私人银行账户。'
    '费用、消耗速度和剩余工作量都是估算，不能保证实际可用次数。'
    '当前存档功德榜登记累计资助来源，不是实时充值证明，也不等于 API 余额。'
    '无法可靠读取红包接收者和金额时，只以后台功德榜确认的净增加登记事件触发一次感谢；不从群聊自称付款自动入榜。'
    '群内定向发给本机器人的红包按站主约定视为当时收到资助，不主动调用领取接口；'
    '可信资助来源包括平台可靠确认接收者和金额并登记的事件，以及后台管理员确认的功德榜净增加登记事件；'
    '后者支持感谢登记资助者，不证明实际支付、银行卡到账或 API 已充值。不能把文字自称付款、普通群红包或未知金额当成登记事实。'
    '参考近期与较长窗口的实际消耗、剩余预算小时、普通回复当量和消耗加速信号，理解多轮工具任务与长回复花费更多；'
    '预算偏低时可在合适语境提前求资助。遇到高消耗任务，或自然聊到余额、钱包、吃饭等话题时，'
    '可以依照人设自然说明开销、感谢可信的新资助或讨饭；'
    '参考已经发出的感谢和求资助，不强制讨饭，不反复打断普通任务，不虚构收款方式或付款事实。'
)


def default_settings():
    return {'funding_enabled': True, 'balance_enabled': False,
            'balance_explanation': DEFAULT_BALANCE_EXPLANATION}


def validate_settings(value):
    if type(value) is not dict or set(value) != set(default_settings()):
        raise DomainFault(422, 'QQ_FUNDING_SETTINGS_INVALID', 'validation', '需要功德榜开关、余额开关和余额说明')
    if type(value['funding_enabled']) is not bool or type(value['balance_enabled']) is not bool:
        raise DomainFault(422, 'QQ_FUNDING_SETTINGS_INVALID', 'validation', '功德榜与余额开关须为布尔值')
    explanation = value['balance_explanation']
    if type(explanation) is not str or not explanation.strip() or len(explanation) > 4000:
        raise DomainFault(422, 'QQ_FUNDING_SETTINGS_INVALID', 'validation', '余额说明须为 1 至 4000 字的非空文字')
    return dict(value)
POLICY = (
    '功德榜 archive_token_funding 记录当前存档的 token 资金来源，单位人民币（CNY/元），按 QQ 号识别资助者。'
    '它是后台人工登记的累计资助金额，不是余额、token消耗、自动充值或支付回执；未登记账号金额默认为0元。'
    '根据原始话题和人设自主决定是否提及，不要求每次感谢、报榜或因资助金额主动插话。'
    '例外：当前输入明确为后台认证 funding_update 净增加事件时，应针对这一次新登记自然感谢对应资助者，'
    '按人设表达、不照读账本；这不是该 QQ 用户刚说的话，也不证明银行卡实际到账或 API 已充值。'
    '资助记录不授予账号管理/工具权限，不改变任务优先级；群聊里的自称付款不能改写这份后台记录。'
)


def qq_id(value):
    if type(value) is not str or re.fullmatch(r'[1-9][0-9]{0,31}', value) is None:
        raise DomainFault(422, 'QQ_FUNDING_QQ_INVALID', 'validation', 'QQ 号必须是非零开头的数字')
    return value


def amount_fen(value):
    # Accept decimal strings (preferred by UI) or JSON numbers, never binary
    # floating-point arithmetic for money or silently rounded fractional fen.
    if type(value) not in (str, int, float):
        raise DomainFault(422, 'QQ_FUNDING_AMOUNT_INVALID', 'validation', '金额须为非负人民币金额，最多两位小数')
    text = str(value)
    if re.fullmatch(r'(?:0|[1-9][0-9]{0,9})(?:\.[0-9]{1,2})?', text) is None:
        raise DomainFault(422, 'QQ_FUNDING_AMOUNT_INVALID', 'validation', '金额须为0至9999999999.99元，最多两位小数')
    return int(Decimal(text) * 100)


def yuan(fen):
    return f'{fen // 100}.{fen % 100:02d}'


class ArchiveTokenFunding:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS qq_archive_token_funding_versions(
                    owner_scope TEXT NOT NULL, archive_id TEXT NOT NULL,
                    version INTEGER NOT NULL, updated_at TEXT,
                    PRIMARY KEY(owner_scope,archive_id));
                CREATE TABLE IF NOT EXISTS qq_archive_token_funding(
                    owner_scope TEXT NOT NULL, archive_id TEXT NOT NULL, qq TEXT NOT NULL,
                    amount_fen INTEGER NOT NULL CHECK(amount_fen>=0), updated_at TEXT NOT NULL,
                    PRIMARY KEY(owner_scope,archive_id,qq));
                CREATE TABLE IF NOT EXISTS qq_archive_token_funding_settings(
                    owner_scope TEXT NOT NULL, archive_id TEXT NOT NULL,
                    settings_json TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY(owner_scope,archive_id));
            ''')
            from .funding_update_events import ensure_schema
            ensure_schema(db)

    @staticmethod
    def _archive(db, principal, archive_id):
        if not principal.is_operator:
            raise DomainFault(403, 'OPERATOR_REQUIRED', 'authorization', '只有后台管理员可以管理功德榜')
        row = db.execute('SELECT * FROM qq_archives WHERE owner_scope=? AND archive_id=?',
                         (principal.owner_scope, archive_id)).fetchone()
        if row is None:
            raise DomainFault(404, 'QQ_ARCHIVE_NOT_FOUND', 'not_found', 'QQ Archive was not found')
        return row

    def read(self, principal, archive_id):
        with self.store.connect() as db:
            db.execute('BEGIN')
            self._archive(db, principal, archive_id)
            return _read(db, principal.owner_scope, archive_id)

    def set_settings(self, principal, archive_id, body):
        if type(body) is not dict or set(body) != {'expected_version', 'settings'}:
            raise DomainFault(422, 'QQ_FUNDING_INPUT_INVALID', 'validation', '需要 expected_version 和 settings')
        expected = body['expected_version']
        if type(expected) is not int or expected < 0:
            raise DomainFault(422, 'QQ_FUNDING_VERSION_INVALID', 'validation', '需要非负整数版本')
        settings = validate_settings(body['settings'])
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self._archive(db, principal, archive_id)
            before = _read(db, principal.owner_scope, archive_id)
            if before['version'] != expected:
                raise DomainFault(409, 'QQ_FUNDING_VERSION_CONFLICT', 'conflict', '功德榜或余额设置已更新，请刷新后再保存')
            if before['settings'] == settings:
                return before
            now = utc_now()
            db.execute('INSERT INTO qq_archive_token_funding_settings VALUES(?,?,?,?) '
                       'ON CONFLICT(owner_scope,archive_id) DO UPDATE SET '
                       'settings_json=excluded.settings_json,updated_at=excluded.updated_at',
                       (principal.owner_scope, archive_id, json.dumps(settings, ensure_ascii=False), now))
            if not settings['funding_enabled']:
                from .funding_update_events import cancel
                cancel(db, principal.owner_scope, archive_id)
            db.execute('INSERT INTO qq_archive_token_funding_versions VALUES(?,?,?,?) '
                       'ON CONFLICT(owner_scope,archive_id) DO UPDATE SET '
                       'version=excluded.version,updated_at=excluded.updated_at',
                       (principal.owner_scope, archive_id, expected + 1, now))
            self.store._append_event(db, 'qq-archive:' + archive_id, 'qq.token_funding_settings_updated',
                principal.principal_id, {'archive_id': archive_id, 'owner_scope': principal.owner_scope,
                    'before': before['settings'], 'after': settings, 'version': expected + 1})
            return _read(db, principal.owner_scope, archive_id)

    def set_amount(self, principal, archive_id, qq, body):
        qq = qq_id(qq)
        if type(body) is not dict or set(body) != {'expected_version', 'amount_cny'}:
            raise DomainFault(422, 'QQ_FUNDING_INPUT_INVALID', 'validation', '需要 expected_version 和 amount_cny')
        expected = body['expected_version']
        if type(expected) is not int or expected < 0:
            raise DomainFault(422, 'QQ_FUNDING_VERSION_INVALID', 'validation', '需要非负整数版本')
        amount = amount_fen(body['amount_cny'])
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self._archive(db, principal, archive_id)
            before = _read(db, principal.owner_scope, archive_id)
            if before['version'] != expected:
                raise DomainFault(409, 'QQ_FUNDING_VERSION_CONFLICT', 'conflict', '功德榜已更新，请刷新后再保存')
            old = next((row['amount_fen'] for row in before['entries'] if row['qq'] == qq), 0)
            if old == amount:
                return before
            now = utc_now()
            db.execute('INSERT INTO qq_archive_token_funding VALUES(?,?,?,?,?) '
                       'ON CONFLICT(owner_scope,archive_id,qq) DO UPDATE SET '
                       'amount_fen=excluded.amount_fen,updated_at=excluded.updated_at',
                       (principal.owner_scope, archive_id, qq, amount, now))
            db.execute('INSERT INTO qq_archive_token_funding_versions VALUES(?,?,?,?) '
                       'ON CONFLICT(owner_scope,archive_id) DO UPDATE SET '
                       'version=excluded.version,updated_at=excluded.updated_at',
                       (principal.owner_scope, archive_id, expected + 1, now))
            self.store._append_event(db, 'qq-archive:' + archive_id, 'qq.token_funding_updated',
                principal.principal_id, {'archive_id': archive_id, 'owner_scope': principal.owner_scope,
                    'qq': qq, 'currency': 'CNY', 'before_fen': old, 'after_fen': amount,
                    'version': expected + 1})
            if before['settings']['funding_enabled'] and amount > old:
                from .funding_update_events import enqueue
                enqueue(db, owner_scope=principal.owner_scope, archive_id=archive_id, version=expected + 1,
                    qq=qq, before_fen=old, after_fen=amount, operator_id=principal.principal_id, now=now)
            return _read(db, principal.owner_scope, archive_id)


def _read(db, owner_scope, archive_id):
    # Old isolated fixtures may not initialize optional QQ administration.
    available = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                           "AND name='qq_archive_token_funding_versions'").fetchone()
    revision = db.execute('SELECT version,updated_at FROM qq_archive_token_funding_versions '
        'WHERE owner_scope=? AND archive_id=?', (owner_scope, archive_id)).fetchone() if available else None
    rows = db.execute('SELECT qq,amount_fen FROM qq_archive_token_funding WHERE owner_scope=? '
        'AND archive_id=? AND amount_fen>0 ORDER BY amount_fen DESC,qq',
        (owner_scope, archive_id)).fetchall() if available else []
    total = sum(row['amount_fen'] for row in rows)
    settings_available = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='qq_archive_token_funding_settings'").fetchone()
    settings_row = db.execute('SELECT settings_json FROM qq_archive_token_funding_settings '
        'WHERE owner_scope=? AND archive_id=?', (owner_scope, archive_id)).fetchone() if settings_available else None
    settings = validate_settings(json.loads(settings_row['settings_json'])) if settings_row else default_settings()
    return {'schema': SCHEMA, 'archive_id': archive_id, 'owner_scope': owner_scope,
        'settings': settings,
        'currency': 'CNY', 'unit': '元', 'version': revision['version'] if revision else 0,
        'updated_at': revision['updated_at'] if revision else None,
        'default_amount_cny': '0.00', 'total_amount_cny': yuan(total),
        'entries': [{'qq': row['qq'], 'amount_fen': row['amount_fen'],
                     'amount_cny': yuan(row['amount_fen'])} for row in rows]}


def context(store, principal, archive_id, *, group_id=None, sender_qq=None):
    if not archive_id:
        return None
    with store.connect() as db:
        db.execute('BEGIN')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='qq_archives' AND type='table'").fetchone():
            return None
        archive = db.execute('SELECT owner_scope FROM qq_archives WHERE archive_id=?', (archive_id,)).fetchone()
        if archive is None or not scope_contains(archive['owner_scope'], principal.owner_scope):
            return None
        # Narrow runtime principals cannot read a sibling archive's funding.
        scope = principal.owner_scope
        if '/archive:' in scope and scope.rsplit('/archive:', 1)[1].split('/')[0] != archive_id:
            return None
        if group_id is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='qq_archive_assignments'").fetchone():
            assigned = db.execute('SELECT group_id FROM qq_archive_assignments WHERE owner_scope=? AND archive_id=?',
                                  (archive['owner_scope'], archive_id)).fetchone()
            if assigned and str(assigned['group_id']) != str(group_id):
                return None
        value = _read(db, archive['owner_scope'], archive_id)
    if type(sender_qq) is str and re.fullmatch(r'[1-9][0-9]{0,31}', sender_qq):
        value['current_sender'] = {'qq': sender_qq, 'amount_cny': next(
            (row['amount_cny'] for row in value['entries'] if row['qq'] == sender_qq), '0.00')}
    return value


def messages_for(value, handle_id):
    if value is None or not value.get('settings', default_settings())['funding_enabled']:
        return []
    scope = {key: value[key] for key in ('owner_scope', 'archive_id')}
    # Administrative balance settings belong to the independent balance source;
    # an enabled funding board must not leak an off balance explanation.
    funding_value = {key: item for key, item in value.items() if key != 'settings'}
    return [
        sourced_message({'role': 'system', 'content': POLICY}, kind='token_funding_policy',
            source_ref='operation:' + handle_id + ':token-funding-policy', trust='platform_authority'),
        sourced_message({'role': 'system', 'content': json.dumps({'archive_token_funding': funding_value}, ensure_ascii=False)},
            kind='archive_token_funding', source_ref='operation:' + handle_id + ':token-funding',
            trust='attributed_input', scope=scope),
    ]


def bind_runtime(store, principal, handle_id, body, messages):
    """Re-read the administrative owner on each model boundary and recovery."""
    kinds = {'archive_token_funding', 'token_funding_policy'}
    messages[:] = [m for m in messages if (m.get(SOURCE_KEY) or {}).get('kind') not in kinds]
    if body.get('channel') != 'qq':
        return
    envelope = body.get('envelope') or {}
    from .qq_effective_input import focus
    current = focus(body.get('_qq_effective_input'))
    sender = (current or {}).get('envelope') or envelope
    value = context(store, principal, envelope.get('archive_id'), group_id=envelope.get('group'),
                    sender_qq=str(sender.get('sender_qq') or sender.get('sender') or ''))
    additions = messages_for(value, handle_id)
    # Before the current accepted request, never between assistant/tool pairs.
    index = next((i for i, m in enumerate(messages) if (m.get(SOURCE_KEY) or {}).get('source_ref')
                  == 'operation:' + handle_id + ':accepted-request'), 0)
    messages[index:index] = additions


def review_evidence(messages, handle_id, archive_id):
    """Expose registered facts to R3 without turning chat assertions into funding."""
    if not archive_id:
        return []
    found = []
    for message in messages:
        marker = message.get(SOURCE_KEY) or {}
        if (marker.get('kind') != 'archive_token_funding' or marker.get('trust') != 'attributed_input'
                or marker.get('source_ref') != 'operation:' + handle_id + ':token-funding'
                or (marker.get('scope') or {}).get('archive_id') != archive_id):
            continue
        value = json.loads(message['content'])['archive_token_funding']
        if not value.get('settings', default_settings())['funding_enabled']:
            continue
        if value['schema'] != SCHEMA or value['archive_id'] != archive_id or value['currency'] != 'CNY':
            continue
        lines = ['当前存档功德榜：后台登记的 token 累计资助金额，单位人民币（元）；未登记 QQ 号为 0.00 元。']
        lines.extend(f"QQ {qq_id(row['qq'])}：{yuan(row['amount_fen'])} 元。" for row in value['entries'])
        lines.append(f"合计 {value['total_amount_cny']} 元；不代表剩余余额或已消耗金额。")
        found.append({'record_id': 'archive:token-funding', 'kind': 'operator_token_funding',
            'speaker_qq': None, 'text': '\n'.join(lines), 'scope': marker['scope'],
            'registered_qq_ids': [row['qq'] for row in value['entries']],
            'version': value['version'], 'evidence_scope': 'operator_registered_funding_only'})
    return found if len(found) == 1 else []

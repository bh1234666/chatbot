"""Conservative consumption estimates from one shared provider account.

No provider price table or currency conversion is involved. Callers must select
samples for the same account/configuration before calling this pure helper.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation, localcontext


_LIMITATIONS = [
    'Balance and spending belong to a shared API account; other groups, processes '
    'and auxiliary model calls may consume the same balance.',
    'Per-call and per-reply averages include shared-account overhead and are '
    'rough references, not a private allocation for this conversation.',
    'Recharge intervals are excluded. Simultaneous recharge and spending cannot '
    'be separated from balance snapshots, so observed spending can be understated.',
    'Remaining work depends on future task size, cache usage and account activity; '
    'these estimates do not guarantee any number of tasks or replies.',
]


def _timestamp(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except (OverflowError, ValueError):
        return None


def _money(value):
    # Never pass binary floats through Decimal for monetary calculations.
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        return None
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError):
        return None
    # An official account may be in arrears. Dropping its newest negative
    # balance would incorrectly reuse an older positive remaining budget.
    return parsed if parsed.is_finite() else None


def _counter(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _decimal_text(value):
    if value == 0:
        return '0'
    text = format(value, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def estimate(samples, currency, now_ts, *, window_seconds=3600):
    """Estimate historical burn without turning missing observations into facts.

    ``observed_window_seconds`` is the first-to-last valid sample span;
    ``spend_observation_seconds`` excludes intervals with a net balance increase.
    A rate requires at least 30 seconds of non-recharge observations. The newest
    valid balance supplies the remaining-work numerator. Monetary values and
    remaining hours are decimal strings; remaining unit counts are integers.
    Invalid, future, old and reverse-ordered samples are ignored, not reordered.
    """
    currency = str(currency).strip().upper()
    result = {
        'currency': currency,
        'basis': 'observed_shared_account_balance_deltas',
        'sample_count': 0,
        'observed_window_seconds': 0.0,
        'spend_observation_seconds': 0.0,
        'excluded_recharge_intervals': 0,
        'spent': None,
        'per_hour': None,
        'avg_per_model_call': None,
        'avg_per_public_reply': None,
        'estimated_model_calls_remaining': None,
        'estimated_public_replies_remaining': None,
        'estimated_hours_remaining': None,
        'status': 'insufficient_samples',
        'limitations': list(_LIMITATIONS),
    }
    now = _timestamp(now_ts)
    window = _timestamp(window_seconds)
    if now is None or window is None or window <= 0 or not currency:
        return result
    if not isinstance(samples, (list, tuple)):
        return result
    usable = []
    last_timestamp = None
    for sample in samples:
        if not isinstance(sample, Mapping):
            continue
        stamp = _timestamp(sample.get('observed_at_unix'))
        balances = sample.get('balances')
        balance = _money(balances.get(currency)) if isinstance(balances, Mapping) else None
        if (stamp is None or balance is None or stamp < now - window or stamp > now
                or (last_timestamp is not None and stamp <= last_timestamp)):
            continue
        usable.append((stamp, balance, _counter(sample.get('model_calls')),
                       _counter(sample.get('public_replies'))))
        last_timestamp = stamp
    result['sample_count'] = len(usable)
    if usable and usable[-1][1] <= 0:
        # Exhaustion is observable even before enough samples exist to infer
        # a burn rate. This does not imply a known spending rate.
        result.update(estimated_model_calls_remaining=0,
                      estimated_public_replies_remaining=0,
                      estimated_hours_remaining='0')
    if len(usable) < 2:
        return result
    result['observed_window_seconds'] = usable[-1][0] - usable[0][0]
    if result['observed_window_seconds'] < 30:
        return result
    with localcontext() as context:
        context.prec = 36
        spent = Decimal(0)
        seconds = Decimal(0)
        units = [0, 0]
        valid_units = [True, True]
        for previous, current in zip(usable, usable[1:]):
            delta = previous[1] - current[1]
            if delta < 0:
                result['excluded_recharge_intervals'] += 1
                continue
            spent += delta
            seconds += Decimal(str(current[0])) - Decimal(str(previous[0]))
            for index in range(2):
                before, after = previous[index + 2], current[index + 2]
                if before is None or after is None or after < before:
                    valid_units[index] = False
                else:
                    units[index] += after - before
        result['spend_observation_seconds'] = float(seconds)
        if seconds < 30:
            return result
        result['spent'] = _decimal_text(spent)
        rate = spent * Decimal(3600) / seconds
        result['per_hour'] = _decimal_text(rate)
        if spent == 0:
            result['status'] = 'no_observed_spend'
            return result
        result['status'] = 'estimated'
        remaining = max(Decimal(0), usable[-1][1])
        result['estimated_hours_remaining'] = _decimal_text(remaining / rate)
        for index, (average_field, remaining_field) in enumerate((
            ('avg_per_model_call', 'estimated_model_calls_remaining'),
            ('avg_per_public_reply', 'estimated_public_replies_remaining'),
        )):
            if valid_units[index] and units[index] > 0:
                average = spent / Decimal(units[index])
                result[average_field] = _decimal_text(average)
                # Divide before rounding the average, to avoid off-by-one floors.
                result[remaining_field] = int(remaining * Decimal(units[index]) / spent)
    return result


def funding_guidance(balance, observation_status, consumption, *, recent_consumption=None,
                     is_available=None, warning_hours=6, low_hours=1,
                     warning_public_replies=100, low_public_replies=20,
                     acceleration_ratio=2):
    """Explain economic urgency without making a send, admission or price decision.

    Thresholds are operator policy, not provider prices. Recent activity may
    shorten the planning horizon; neither horizon belongs solely to this group.
    A stale balance never supports a claim of *current* exhaustion or urgency.
    """
    result = {
        'state': 'unknown', 'account_scope': 'shared_provider_account',
        'basis': 'operator_thresholds_on_observed_shared_account_estimates',
        'thresholds': {'warning_hours': warning_hours, 'low_hours': low_hours,
                       'warning_public_replies': warning_public_replies,
                       'low_public_replies': low_public_replies,
                       'acceleration_ratio': acceleration_ratio},
        'estimated_hours_remaining': None,
        'estimated_public_reply_equivalents_remaining': None,
        'spend_accelerating': None, 'recent_to_window_burn_ratio': None,
        'reasons': [], 'support_expression': 'optional_when_natural',
        'ordinary_reply_cost': None, 'recorded_main_round_cost': None,
        'task_cost_interpretation': (
            '普通回复均值包含共享账户开销；复杂任务的多轮模型、长上下文和输出可能远贵于一次普通回复。'
            '可用计划中的模型轮数乘轮均值作粗略参考，但未计入的辅助调用、缓存变化和外部用量使它不是报价或保证。'),
        'behavior': (
            '预算偏紧或近期消耗加速时，可在合适话题或高消耗任务开始前自然说明开销、求资助；'
            '已有感谢或求资助后参考对话避免重复催促，不逐轮讨饭，不把未知余额说成没钱。'
            '即使预算充足，高消耗工作也可自然解释成本；不得把资助作为已接任务的追加条件。'),
    }
    if observation_status == 'stale':
        result.update(state='last_known_only', reasons=['balance_observation_stale'])
        return result
    amount = _money(balance)
    if observation_status != 'ok' or amount is None:
        result['reasons'] = ['balance_observation_unavailable']
        return result
    if amount <= 0:
        result.update(state='exhausted', estimated_hours_remaining='0',
                      estimated_public_reply_equivalents_remaining=0,
                      reasons=['nonpositive_observed_balance'])
        return result
    if is_available is False:
        result.update(state='provider_unavailable', reasons=['official_account_not_available'])
        return result
    consumption = consumption if isinstance(consumption, Mapping) else {}
    recent_consumption = recent_consumption if isinstance(recent_consumption, Mapping) else {}
    currency = consumption.get('currency') or recent_consumption.get('currency')
    candidates = [item for item in (consumption, recent_consumption)
                  if item.get('status') == 'estimated' and item.get('currency') == currency]
    if not candidates:
        result['reasons'] = ['insufficient_spending_observations']
        return result
    hours = [_money(item.get('estimated_hours_remaining')) for item in candidates]
    hours = [value for value in hours if value is not None and value >= 0]
    replies = [_counter(item.get('estimated_public_replies_remaining')) for item in candidates]
    replies = [value for value in replies if value is not None]
    if hours:
        result['estimated_hours_remaining'] = _decimal_text(min(hours))
    if replies:
        result['estimated_public_reply_equivalents_remaining'] = min(replies)
    # The same-currency recent rate helps the model notice a new expensive burst
    # that a longer, mostly idle window would otherwise conceal.
    long_rate = _money(consumption.get('per_hour')) if consumption in candidates else None
    recent_rate = _money(recent_consumption.get('per_hour')) if recent_consumption in candidates else None
    if long_rate is not None and long_rate > 0 and recent_rate is not None and recent_rate >= 0:
        ratio = recent_rate / long_rate
        result['recent_to_window_burn_ratio'] = _decimal_text(ratio)
        result['spend_accelerating'] = ratio >= Decimal(str(acceleration_ratio))
    for key, source in (('ordinary_reply_cost', 'avg_per_public_reply'),
                        ('recorded_main_round_cost', 'avg_per_model_call')):
        costs = [_money(item.get(source)) for item in candidates]
        costs = [value for value in costs if value is not None and value >= 0]
        if costs:
            result[key] = _decimal_text(max(costs))
    low = ((hours and min(hours) <= Decimal(str(low_hours)))
           or (replies and min(replies) <= low_public_replies))
    warning = ((hours and min(hours) <= Decimal(str(warning_hours)))
               or (replies and min(replies) <= warning_public_replies))
    if low:
        result.update(state='low', reasons=['estimated_remaining_budget_below_low_threshold'])
    elif warning:
        result.update(state='watch', reasons=['estimated_remaining_budget_below_warning_threshold'])
    else:
        result.update(state='comfortable' if hours or replies else 'unknown',
                      reasons=['estimated_horizon_above_warning_threshold' if hours or replies
                               else 'remaining_work_estimate_unavailable'])
    if result['spend_accelerating']:
        result['reasons'].append('recent_shared_account_spending_accelerated')
    return result

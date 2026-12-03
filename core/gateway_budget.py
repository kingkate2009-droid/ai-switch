"""UTC-day admission accounting for gateway traffic, in integer micro-USD."""
from decimal import Decimal, ROUND_CEILING
import logging
import threading
import time

from core.data import edit_kv_payload, load_kv_payload
from core.pricing import get_model_price

LEDGER = 'gateway_daily_budget_usage'


def policy(value):
    if not isinstance(value, dict) or value.keys() - {'requests', 'usd'}:
        raise ValueError('Expected daily_budget with requests and/or usd')
    if 'requests' in value and (type(value['requests']) is not int or not 0 <= value['requests'] <= 10**9):
        raise ValueError('Daily request limit must be an integer from 0 to 1,000,000,000')
    if 'usd' in value:
        v = value['usd']
        if type(v) not in (float, int) or not 0 <= v <= 10**6 or Decimal(str(v)).normalize().as_tuple().exponent < -6:
            raise ValueError('Daily USD limit must be 0–1,000,000 with at most six decimals')
    return dict(value)


def scopes(downstream, group=None):
    return {kind + ':' + str(row['id']): policy(row['daily_budget'])
            for kind, row in [('downstream', downstream), ('group', group)] if row and row.get('daily_budget')}


def quote(member, context):
    """Upper bound for one token-priced generation, at admission-time local rates."""
    if not member:
        return None
    payload = member['payload']
    config = payload.get('generationConfig', payload.get('generation_config', {}))
    if not isinstance(config, dict) or any(v != 1 for v in (payload.get('n', 1), payload.get('best_of', 1),
                         config.get('candidateCount', 1), config.get('candidate_count', 1))):
        return None
    p = get_model_price(member['model'])
    if not p.get('known'):
        return None
    rates = [Decimal(str(p[k])) for k in ('input', 'output')]
    if not all(r.is_finite() and r >= 0 for r in rates) or (any(rates) and not context):
        return None
    return int(((context or 0) * sum(rates)).to_integral_value(rounding=ROUND_CEILING)), rates


class Denied(Exception):
    def __init__(self, code, scope, reset):
        self.code, self.scope, self.reset = code, scope, reset


def snapshot():
    day = int(time.time() // 86400)
    saved = load_kv_payload(LEDGER, {})
    return {'reset_at': (day+1)*86400, 'usage': saved.get('usage', {}) if saved.get('day') == day else {}}


def admit(limits, first, price):
    """Commit request and cost for BOTH scopes before send. Failure rolls both back."""
    if not limits:
        return None
    cost = price[0] if price else None
    money_keys = [key for key, cfg in limits.items() if 'usd' in cfg]
    with edit_kv_payload(LEDGER, {}) as saved:
        day = int(time.time() // 86400)
        reset = (day + 1) * 86400
        if saved.get('day') != day:
            saved.update(day=day, usage={})
        for key, cfg in limits.items():
            usage = saved['usage'].setdefault(key, dict(requests=0, micro_usd=0))
            if first and 'requests' in cfg and usage['requests'] >= cfg['requests']:
                raise Denied('request_budget', key, reset)
            if 'usd' in cfg:
                if cost is None:
                    raise Denied('budget_cost_unknown', key, reset)
                if usage['micro_usd'] + cost > int(Decimal(str(cfg['usd'])) * 1_000_000):
                    raise Denied('cost_budget', key, reset)
                usage['micro_usd'] += cost
            usage['requests'] += int(first)
    if not money_keys:
        return None
    lock = threading.Lock()
    settled = False

    def settle(counts):
        nonlocal settled
        if not {'input_tokens','output_tokens'} <= counts.keys():
            return  # Missing final usage: retain full reservation until reset.
        rates = price[1]
        actual = int((counts['input_tokens'] * rates[0] + counts['output_tokens'] * rates[1]).to_integral_value(rounding=ROUND_CEILING))
        with lock:
            if settled:
                return
            settled = True
            try:
                with edit_kv_payload(LEDGER, {}) as ledger:
                    if ledger.get('day') == day:
                        for key in money_keys:
                            ledger['usage'][key]['micro_usd'] += actual - cost
            except Exception:
                logging.getLogger(__name__).error('Could not settle gateway budget; reservation retained')
    return settle

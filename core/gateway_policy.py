"""Local scheduling from observed usage and saved evaluation results only."""
import math
import re
import json
import logging
import time
import uuid

from core.data import edit_kv_payload

from core.pricing import get_model_price
from core.quality_benchmarks import select_cases, suite_id


def rank_intent(members, body):
    """Stable preference, never an authorization rule. Inspect only the last user turn."""
    messages = body.get('messages')
    content = next((m.get('content') for m in reversed(messages)
                    if isinstance(m, dict) and m.get('role') == 'user'), '') if isinstance(messages, list) else ''
    text = content[:8192].lower() if isinstance(content, str) else ''
    intent = 'general'
    for kind, pattern in (
        ('translate', r'翻译|翻譯|译成|譯成|\btranslate\b'),
        ('summary', r'总结|總結|概括|摘要|\bsummari[zs]e\b|\bsummary\b'),
        ('code', r'```|代码|代碼|编程|程式碼|\b(code|debug|refactor|python|javascript|sql)\b'),
    ):
        if re.search(pattern, text):
            intent = kind
            break
    ordered = sorted(members, key=lambda m: m.get('intent', 'general') != intent)
    first = ordered[0]
    return ordered, dict(intent=intent, reason='intentMatch' if first.get('intent', 'general') == intent else 'intentDefault',
                         first={k: first[k] for k in ('vendor_id', 'key_id', 'model')})


def member_options(row):
    options = {}
    if 'intent' in row:
        if row['intent'] not in ('general', 'code', 'summary', 'translate'):
            raise ValueError('Invalid member intent')
        options['intent'] = row['intent']
    if 'video_cancel' in row:
        if type(row['video_cancel']) is not bool:
            raise ValueError('video_cancel must be a boolean')
        if row['video_cancel']:
            options['video_cancel'] = True
    if 'advisor' in row:
        if type(row['advisor']) is not bool:
            raise ValueError('advisor must be a boolean')
        if row['advisor']:
            options['advisor'] = True
    for key, low, high in [('weight', 1, 100), ('max_concurrent', 0, 256)]:
        if key in row:
            val = row[key]
            if type(val) is not int or not low <= val <= high:
                raise ValueError(f'{key} must be an integer from {low} to {high}')
            options[key] = val
    return options


def reserve(scope, limit, deadline):
    """Fence each attempt with its own lease; a crashed holder ages out after its deadline."""
    key = json.dumps(scope, separators=(',', ':'))
    ticket = uuid.uuid4().hex
    with edit_kv_payload('gateway_slots', {}) as slots:
        now = time.time()
        for stale in [t for t, (_, expiry) in slots.items() if expiry <= now]:
            del slots[stale]
        if limit and sum(member == key for member, _ in slots.values()) >= limit:
            return None
        slots[ticket] = [key, now + max(0, deadline - time.monotonic()) + 5]

    def release():
        try:
            with edit_kv_payload('gateway_slots', {}) as slots:
                slots.pop(ticket, None)
        except Exception:
            logging.getLogger(__name__).error('Could not release gateway slot; lease will expire')
    return release


def _workload(group, stream, history):
    # Compare rates against the SAME representative workload, not different answer lengths.
    pairs = []
    for row in history[:500]:
        if (row.get('group_id') != group['id'] or row.get('downstream_id') != group['downstream_id']
                or row.get('protocol') != group['protocol'] or row.get('stream') is not stream):
            continue
        for a in row.get('attempts', []):
            usage = a.get('usage') or {}
            pair = (usage.get('input_tokens'), usage.get('output_tokens'))
            if a.get('status') == 'success' and all(type(x) is int and 0 <= x < 2**53 for x in pair) and any(pair):
                pairs.append(pair)
                if len(pairs) >= 20:
                    return pairs
    return pairs


def rank_policy(group, members, stream, history, turn):
    strategy = group['strategy']
    scores = {}
    info = {}
    if strategy == 'weighted':
        slot = turn % sum(m.get('weight', 1) for m in members)
        for first in members:
            slot -= first.get('weight', 1)
            if slot < 0:
                break
        ordered = [first] + [m for m in members if m is not first]
        info['weight'] = first.get('weight', 1)
        reason = 'weighted'
    else:
        if strategy == 'low_cost':
            pairs = _workload(group, stream, history)
            info['samples'] = len(pairs)
            if len(pairs) >= 3:
                pin, pout = (sum(col) / len(pairs) for col in zip(*pairs))
                for m in members:
                    try:
                        price = get_model_price(m['model'])
                        rates = price['input'], price['output']
                        if price['known'] and all(type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in rates):
                            value = (pin * rates[0] + pout * rates[1]) / 1_000_000
                            if math.isfinite(value):
                                scores[id(m)] = value
                    except (LookupError, ValueError, TypeError, OverflowError, OSError):
                        continue
        else:
            suite = suite_id('standard', 1)
            total = len(select_cases('standard'))
            for m in members:
                records = m['key'].get('quality_scores') or {}
                r = records.get(m['model']) if isinstance(records, dict) else None
                score = r.get('score') if isinstance(r, dict) else None
                if (type(score) in (int, float) and 0 <= score <= 100 and r.get('status') == 'completed'
                        and r.get('suite_id') == suite and r.get('endpoint') == m['upstream_protocol']
                        and r.get('completed') == r.get('total') == total):
                    scores[id(m)] = -score
        ordered = sorted(members, key=lambda m: scores.get(id(m), float('inf')))
        reason = strategy
        if not scores or turn % 5 == 4:
            reason = 'policy_explore' if scores else 'policy_insufficient'
            first = members[(turn // 5 if scores else turn) % len(members)]
            ordered = [first] + [m for m in ordered if m is not first]
        first = ordered[0]
        value = scores.get(id(first))
        if strategy == 'low_cost':
            info['estimated_usd'] = round(value, 8) if value is not None else None
        else:
            info.update(score=-value if value is not None else None, samples=total if value is not None else 0)
    return ordered, dict(info, reason=reason, first={k: first[k] for k in ('vendor_id', 'key_id', 'model')})

"""Rank already eligible, protocol-prepared candidates from bounded gateway history."""


def _key(member):
    return tuple(member.get(k) for k in ('vendor_id', 'key_id', 'model', 'upstream_protocol'))


def rank_latency(group, members, stream, history, turn):
    samples = {_key(m): [] for m in members}
    for row in history[:500]:
        if (row.get('group_id') != group['id'] or row.get('protocol') != group['protocol']
                or row.get('downstream_id') != group['downstream_id'] or row.get('stream') is not stream):
            continue
        for a in row.get('attempts', []):
            bucket = samples.get(_key(a))
            ms = a.get('elapsed_ms')
            if bucket is not None and len(bucket) < 20 and a.get('status') == 'success' and type(ms) is int and ms >= 0:
                bucket.append(ms)

    # Nearest-rank P50, as in the request metrics view.
    medians = {key: sorted(values)[(len(values) - 1) // 2] for key, values in samples.items() if len(values) >= 3}
    ordered = sorted(members, key=lambda m: medians.get(_key(m), float('inf')))
    reason = 'latency_ranked'
    if not medians or turn % 5 == 4:
        reason = 'latency_explore' if medians else 'latency_cold'
        first = members[((turn // 5) if medians else turn) % len(members)]
        ordered = [first] + [m for m in ordered if m is not first]
    key = _key(ordered[0])
    return ordered, dict(reason=reason, first={k: ordered[0][k] for k in ('vendor_id', 'key_id', 'model')},
                         samples=len(samples[key]), p50_ms=medians.get(key))

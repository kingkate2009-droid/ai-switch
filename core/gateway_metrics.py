"""Summarize the newest-first window of finalized gateway traces."""
from dataclasses import dataclass, field
from math import ceil


@dataclass
class _Bucket:
    name: str
    samples: int = 0
    successes: int = 0
    fallbacks: int = 0
    durations: list = field(default_factory=list)

    def add(self, row, fallback):
        self.samples += 1
        self.successes += row.get('status') == 'success'
        self.fallbacks += fallback
        elapsed = row.get('elapsed_ms')
        if type(elapsed) is int and elapsed >= 0:
            self.durations.append(elapsed)

    def summary(self, id_):
        durations = sorted(self.durations)
        def percentile(q):
            return durations[ceil(len(durations) * q) - 1] if durations else None
        return dict(id=id_, name=self.name, samples=self.samples, successes=self.successes,
                    fallbacks=self.fallbacks, success_pct=round(100 * self.successes / self.samples, 1),
                    fallback_pct=round(100 * self.fallbacks / self.samples, 1), latency_samples=len(durations),
                    p50_ms=percentile(.5), p95_ms=percentile(.95))


def request_metrics(traces):
    groups, vendors = {}, {}
    seen = set()
    unattributed = direct = 0
    for row in traces[:500]:
        rid = row.get('id')
        if not rid or rid in seen or row.get('status') == 'running':
            continue
        seen.add(rid)
        attempts = [a for a in row.get('attempts', []) if a.get('upstream_protocol')]
        gid = row.get('group_id')
        if gid:
            groups.setdefault(gid, _Bucket(row.get('group_name') or gid)).add(row, len(attempts) > 1 and row.get('strategy') != 'fusion')
        elif 'group_id' in row:
            direct += 1
        else:
            unattributed += 1
        for index, attempt in enumerate(attempts):
            vid = attempt['vendor_id']
            vendors.setdefault(vid, _Bucket(attempt.get('vendor_name') or vid)).add(attempt, index > 0 and row.get('strategy') != 'fusion')
        advisor = row.get('advisor') or {}
        if advisor.get('sent'):
            vid = advisor['vendor_id']
            vendors.setdefault(vid, _Bucket(advisor.get('vendor_name') or vid)).add(advisor, False)

    def summaries(buckets):
        return sorted((b.summary(k) for k, b in buckets.items()), key=lambda b: (-b['samples'], b['id']))

    return dict(requests=len(seen), window_limit=500, direct_requests=direct, unattributed_requests=unattributed,
                groups=summaries(groups), vendors=summaries(vendors))

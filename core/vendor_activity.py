"""Read-only vendor activity ranking; never import logs or trigger probes."""
from datetime import datetime, timezone

from core import data


def usage_ranking(vendor_ids):
    valid = {str(ident) for ident in vendor_ids}
    ranked = {}
    for record in data._load_usage_raw():
        if not isinstance(record, dict):
            continue
        ident = str(record.get('vendor_id') or '')
        source = str(record.get('source') or '').lower()
        if (ident not in valid or record.get('_sample') or record.get('_synthetic')
                or any(word in source for word in ('health', 'probe', 'quality', 'benchmark', 'sample', 'synthetic'))):
            continue
        row = ranked.setdefault(ident, {'count': 0, 'last_used_at': ''})
        row['count'] += 1
        timestamp = str(record.get('timestamp') or '')
        try:
            moment = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
            # Older proxy records use local naive wall-clock timestamps.
            timestamp = moment.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            timestamp = ''
        row['last_used_at'] = max(row['last_used_at'], timestamp)
    return ranked

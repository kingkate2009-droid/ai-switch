"""Durable chat liveness with server-owned turn status and route attribution."""
from datetime import datetime, timezone
import json
import re
import time
import uuid

from core import data

STORE = 'monitor_chat_sessions_v2'
LIMIT = 2000
ACTIVE_SECONDS = 180
SESSION_ID = re.compile(r'^[A-Za-z0-9_-]{1,100}$')


def _valid(ident):
    return isinstance(ident, str) and SESSION_ID.fullmatch(ident)


def _stamp(now):
    return datetime.fromtimestamp(now, timezone.utc).isoformat()


def _event(row, now, status):
    row['events'] = (row['events'] + [{'at': _stamp(now), 'status': status}])[-30:]


def _live(row, now):
    return not row.get('closed') and now - max(row['heartbeat'], row.get('turn_at', 0)) <= ACTIVE_SECONDS


def _row(rows, ident, now):
    if ident not in rows:
        if len(rows) >= LIMIT:
            oldest = min((k for k in rows if not _live(rows[k], now)),
                         key=lambda k: rows[k]['heartbeat'], default=None)
            if oldest is None:
                raise OverflowError('session_capacity')
            del rows[oldest]
        rows[ident] = dict(session_id=ident, created_at=_stamp(now), heartbeat=now, events=[])
        _event(rows[ident], now, 'open')
    return rows[ident]


def update(payload):
    """Accept liveness only. Browser reports cannot change turn or route data."""
    if not isinstance(payload, dict):
        raise ValueError('invalid_body')
    status = payload.get('status', 'open')
    ids = payload.get('session_ids', [payload.get('session_id')])
    if not isinstance(ids, list) or not 1 <= len(ids) <= 40 or not all(map(_valid, ids)):
        raise ValueError('invalid_session_id')
    if status not in ('open', 'closed'):
        raise ValueError('invalid_status')
    now = time.time()
    with data.edit_kv_payload(STORE, {}) as rows:
        for ident in dict.fromkeys(ids):
            row = _row(rows, ident, now)
            if row.get('closed'):
                continue
            if status == 'closed':
                row.update(closed=True, turn=None)
                _event(row, now, 'closed')
            elif not row.get('turn') and not _live(row, now):
                _event(row, now, 'open')
            row['heartbeat'] = now
    return {'reported': len(set(ids))}


def _edit_turn(ident, turn, target, outcome):
    now = time.time()
    with data.edit_kv_payload(STORE, {}) as rows:
        if outcome == 'running':
            row = _row(rows, ident, now)
            row.update(turn=turn, turn_at=now, target=target, last_result=None, closed=False)
        else:
            row = rows.get(ident)
            if not row or row.get('turn') != turn:
                return
            row['turn_at'] = now
            if outcome == 'heartbeat':
                return
            row.update(turn=None, last_result=outcome)
            if outcome == 'completed' and target.get('vendor_id') and target.get('key_id'):
                row['route'] = target
        _event(row, now, outcome)


def observe(stream, ident, target, logger):
    """Capture stream boundaries independently of browser SSE consumption."""
    if not _valid(ident):
        yield from stream
        return
    turn = uuid.uuid4().hex

    def record(route, outcome):
        try:
            _edit_turn(ident, turn, route, outcome)
        except Exception as exc:
            logger.warning('Chat monitor update failed: %s', type(exc).__name__)

    outcome = None
    deadline = time.monotonic() + 30
    record(target, 'running')
    try:
        for frame in stream:
            if frame.startswith('event: done\n'):
                route = target
                if target['backend'] == 'gateway_group':
                    meta = json.loads(frame.split('\n', 2)[1][6:])
                    route = {**target, 'vendor_id': meta.get('actual_vendor_id'),
                             'key_id': meta.get('actual_key_id'), 'model': meta.get('actual_model')}
                outcome = 'completed'
                record(route, outcome)
            elif frame.startswith('event: error\n'):
                outcome = 'interrupted'
                record(target, outcome)
            elif outcome is None and time.monotonic() >= deadline:
                record(target, 'heartbeat')
                deadline = time.monotonic() + 30
            yield frame
    finally:
        try:
            close = getattr(stream, 'close', None)
            if close is not None:
                close()
        finally:
            if outcome is None:
                record(target, 'interrupted')


def list_sessions(session_id=None, *, history=False):
    rows = data.load_kv_payload(STORE, {})
    if session_id is not None:
        rows = {session_id: rows[session_id]} if session_id in rows else {}
    now = time.time()
    vendors = None
    result = []
    for row in rows.values():
        live = _live(row, now)
        turn_stale = bool(row.get('turn')) and now - row.get('turn_at', 0) > ACTIVE_SECONDS
        status = ('closed' if row.get('closed') else 'interrupted' if not live or turn_stale else
                  'running' if row.get('turn') else 'interrupted' if row.get('last_result') == 'interrupted' else 'open')
        route = dict(row.get('route', {}))
        if route:
            if vendors is None:
                vendors = {str(v['id']): v for v in data.get_vendors()}
            vendor = vendors.get(route['vendor_id'], {})
            key = next((k for k in vendor.get('keys', []) if str(k['id']) == route['key_id']), {})
            route.update(vendor_name=vendor.get('name') or vendor.get('provider') or route['vendor_id'],
                         key_name=key.get('name') or route['key_id'])
        item = {k: row[k] for k in ('session_id', 'created_at')}
        target = row.get('target', {})
        selected_vendor = selected_key = None
        if target.get('vendor_id'):
            if vendors is None:
                vendors = {str(v['id']): v for v in data.get_vendors()}
            selected_vendor_obj = vendors.get(str(target['vendor_id']), {})
            selected_key_obj = next((k for k in selected_vendor_obj.get('keys', [])
                                     if str(k['id']) == str(target.get('key_id'))), {})
            selected_vendor = selected_vendor_obj.get('name') or selected_vendor_obj.get('provider') or target['vendor_id']
            selected_key = selected_key_obj.get('name') or target.get('key_id')
        active = live and not turn_stale
        item.update(status=status, active=active, stale=(not active) and status != 'closed',
                    updated_at=_stamp(max(row['heartbeat'], row.get('turn_at', 0))), backend=target.get('backend', 'web_chat'),
                    model=target.get('model'), group_id=target.get('group_id'),
                    vendor_id=target.get('vendor_id'), key_id=target.get('key_id'),
                    last_result=row.get('last_result'),
                    selected_vendor=selected_vendor, selected_key=selected_key,
                    actual_vendor_id=route.get('vendor_id'), actual_key_id=route.get('key_id'),
                    actual_vendor=route.get('vendor_name'), actual_key=route.get('key_name'),
                    actual_model=route.get('model'))
        if history:
            item['events'] = row['events']
        result.append(item)
    return sorted(result, key=lambda item: item['updated_at'], reverse=True)

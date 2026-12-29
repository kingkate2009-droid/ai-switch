"""Single-click check-in task queue for the user's existing Chrome profile."""
from copy import deepcopy
from datetime import datetime, timezone
import ipaddress
import re
import time
from urllib.parse import urlsplit
import uuid

import idna

from core import data
from core.checkin_time import checkin_day

STORE = 'browser_checkin_jobs_v1'
ACTIVE = {'queued', 'needs_permission', 'opening', 'waiting_button', 'needs_login', 'needs_captcha', 'verifying'}
PENDING = {'queued', 'needs_permission'}
TASK_TIMEOUT_SECONDS = 5 * 60


def _checkin_site(vendor):
    """Return the configured URL and a Chrome match pattern, never a wildcard host."""
    if (not vendor or vendor.get('archived') or vendor.get('checkin_enabled') is False
            or not vendor.get('browser_checkin_enabled', True)):
        return None
    url = str(vendor.get('checkin_url') or '').strip()
    if (not url or '\\' in url or re.search(r'[\x00-\x20\x7f]', url)
            or re.search(r'%(?:0[0-9a-f]|1[0-9a-f]|7f)', url, re.I)):
        return None
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if parsed.scheme not in ('http', 'https') or not host or parsed.username is not None:
            return None
        _ = parsed.port  # Validate the navigation URL; Chrome host patterns omit ports.
        if ':' in host:
            host = '[' + ipaddress.IPv6Address(host).compressed + ']'
            if '%' in host:
                return None
        else:
            host = idna.encode(host, uts46=True, std3_rules=True).decode('ascii')
            tail = host.rstrip('.').rsplit('.', 1)[-1]
            if re.fullmatch(r'(?:[0-9]+|0x[0-9a-f]*)', tail, re.I):
                if host != str(ipaddress.IPv4Address(host)):
                    return None
    except ValueError:
        return None
    return url, f'{parsed.scheme}://{host}/*'


def supports_browser_checkin(vendor):
    if not vendor or vendor.get('archived'):
        return False
    return _checkin_site(dict(vendor, checkin_enabled=True, browser_checkin_enabled=True)) is not None


def _today():
    return checkin_day()


def _vendor_unavailable(vendor):
    availability = vendor.get('availability') if isinstance(vendor, dict) else None
    if isinstance(availability, dict) and availability.get('reachable') is False:
        return True
    return str((vendor or {}).get('status') or '').lower() in {'unreachable', 'banned'}


def _already_checked_in(vendor, key=None, account=None, day=None):
    day = day or _today()
    rows = [account] if account is not None else [key] if key is not None else [vendor]
    for row in rows:
        if not isinstance(row, dict):
            continue
        record = (row.get('checkin_log') or {}).get(day, {})
        if row.get('checkin_last') == day or (isinstance(record, dict) and record.get('status') in {'success', 'done'}):
            return True
    return False


def extension_sites():
    sites = (_checkin_site(vendor) for vendor in data.get_vendors())
    return sorted({site[1] for site in sites if site})


def extension_next(origins):
    """Only claim work after the extension reports grants for its profile."""
    granted = set(origins)
    cancel_ids = []
    with data.edit_kv_payload(STORE, {}) as saved:
        for row in saved.values():
            if row.get('cancel_requested') and row['status'] in ACTIVE:
                cancel_ids.append(row['id'])
            elif row.pop('stop_pending', False):
                cancel_ids.append(row['id'])
    pending = [row for row in saved.values() if row['status'] in PENDING
               and not row.get('account_id') and not row.get('cancel_requested')]
    if not pending:
        return {'task': None, 'cancel_ids': cancel_ids}
    vendor_by_id = {v['id']: v for v in data.get_vendors()}
    sites = {v['id']: _checkin_site(v) for v in vendor_by_id.values()}
    changes = []
    for row in pending:
        vendor = vendor_by_id.get(row['vendor_id']) or {}
        site = sites.get(row['vendor_id'])
        key_id = str(row.get('key_id') or '')
        account_id = str(row.get('account_id') or '')
        key = None
        if key_id:
            key = data.get_key(row['vendor_id'], key_id)
            if not key or key.get('archived') or key.get('enabled') is False:
                site = None
        account = None
        if account_id:
            account = data.get_checkin_account(row['vendor_id'], account_id)
            if not account or account.get('_secrets_locked') or not account.get('password'):
                site = None
        if _vendor_unavailable(vendor) or _already_checked_in(vendor, key, account):
            site = None
        if site is None or row['status'] == 'queued' or site[1] in granted:
            changes.append((row['id'], site, vendor, key, account))
    if not changes:
        return {'task': None, 'cancel_ids': cancel_ids}
    task = None
    with data.edit_kv_payload(STORE, {}) as rows:
        for ident, site, vendor, key, account in changes:
            row = rows.get(ident)
            if not row or row['status'] not in PENDING or row.get('cancel_requested') or row.get('clicked'):
                continue
            account_id = str(row.get('account_id') or '')
            if site is None:
                code = 'already_checked_in' if _already_checked_in(vendor, key, account) else 'vendor_unavailable' if _vendor_unavailable(vendor) else 'account_or_key_unavailable' if account_id else 'key_or_url_unavailable'
                row.update(status='failed', code=code, finished_at=_now())
            elif site[1] not in granted:
                row.update(status='needs_permission', code='needs_permission')
            else:
                row.update(status='opening', code='opening', heartbeat=time.time(),
                           method='browser_account' if account_id else
                           'browser_script' if vendor.get('browser_checkin_script') else 'browser')
                vendor = vendor_by_id.get(row['vendor_id']) or {}
                task = {'id': ident, 'vendor_id': row['vendor_id'], 'key_id': row.get('key_id') or '',
                        'account_id': row.get('account_id') or '',
                        'url': site[0], 'origin': site[1],
                        'script': str(vendor.get('browser_checkin_script') or '')[:20000]}
                break
    return {'task': task, 'cancel_ids': cancel_ids}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _snapshot(row):
    result = deepcopy(row)
    # Permit a full check-in window; the UI records a terminal timeout at five
    # minutes and asks the extension to stop the task.
    timeout = TASK_TIMEOUT_SECONDS + 30
    if result['status'] in ACTIVE - PENDING and time.time() - result.get('heartbeat', 0) > timeout:
        result.update(status='interrupted', code='interrupted')
    return result


def jobs():
    return [_snapshot(row) for row in data.load_kv_payload(STORE, {}).values()]


def get_job(ident):
    row = data.load_kv_payload(STORE, {}).get(ident)
    return _snapshot(row) if row else None


def cancel(ident, *, timeout=False):
    with data.edit_kv_payload(STORE, {}) as rows:
        row = rows.get(ident)
        if row is None:
            return None
        if timeout and row['status'] in ACTIVE:
            row.update(status='failed', code='timeout', cancel_requested=False, stop_pending=True, finished_at=_now())
            date = _today()
            row['date'] = date
            vendor_id, key_id, account_id = row['vendor_id'], row.get('key_id') or '', row.get('account_id') or ''
            entry = {'status': 'failed', 'error': 'timeout', 'ts': _now(),
                     'method': row.get('method') or 'browser'}
        else:
            entry = None
        if row['status'] in ACTIVE:
            row['cancel_requested'] = True
            if row['status'] in PENDING:
                row.update(status='cancelled', code='cancelled', finished_at=_now())
        result = _snapshot(row)
    if entry:
        if account_id:
            if data.secrets_unlocked() and not data.is_read_only():
                data.record_checkin_account(vendor_id, account_id, date, entry)
        elif key_id:
            data.record_key_checkin(vendor_id, key_id, date, entry)
        else:
            data.record_checkin(vendor_id, date, entry)
    return result


def start(vendor_id, key_id=None, account_id=None):
    if data.is_read_only():
        raise ValueError('read_only')
    vendor = data.get_vendor(vendor_id)
    if not vendor or vendor.get('archived'):
        raise ValueError('vendor_not_found')
    if not vendor.get('checkin_enabled', True):
        raise ValueError('checkin_disabled')
    if not vendor.get('browser_checkin_enabled', True):
        raise ValueError('browser_checkin_disabled')
    if _vendor_unavailable(vendor):
        raise ValueError('vendor_unavailable')
    if key_id is not None and account_id is not None:
        raise ValueError('one_identity_only')
    key = data.get_key(vendor_id, str(key_id)) if key_id is not None else None
    if key_id is not None and (not key or key.get('archived') or key.get('enabled') is False):
        raise ValueError('key_not_found')
    account = data.get_checkin_account(vendor_id, str(account_id)) if account_id is not None else None
    if account_id is not None and (not account or account.get('_secrets_locked')
                                   or account.get('enabled') is False or not account.get('password')):
        raise ValueError('account_unavailable')
    if account_id is not None:
        from core.checkin_accounts import validate_login_config
        validate_login_config(account.get('login') or {}, vendor)
    if _already_checked_in(vendor, key, account):
        raise ValueError('already_checked_in')
    if _checkin_site(vendor) is None:
        raise ValueError('invalid_checkin_url')
    existing = next((j for j in jobs() if j['vendor_id'] == vendor_id
                     and str(j.get('key_id') or '') == str(key_id or '')
                     and str(j.get('account_id') or '') == str(account_id or '')
                     and j['status'] in ACTIVE), None)
    if existing:
        return existing
    ident = uuid.uuid4().hex
    try:
        row = {'id': ident, 'vendor_id': vendor_id, 'key_id': str(key_id) if key_id is not None else '',
               'account_id': str(account_id) if account_id is not None else '',
               'status': 'queued', 'code': 'queued',
               'started_at': _now(), 'heartbeat': time.time(), 'clicked': False,
               'cancel_requested': False, 'date': _today(),
               'method': 'browser_account' if account_id is not None else
                         'browser_script' if vendor.get('browser_checkin_script') else 'browser'}
        with data.edit_kv_payload(STORE, {}) as rows:
            # Recheck under the SQLite write transaction. Two simultaneous
            # starts for the same login must reuse one job, not replace it.
            for current in rows.values():
                if (current['vendor_id'] == vendor_id
                        and str(current.get('key_id') or '') == str(key_id or '')
                        and str(current.get('account_id') or '') == str(account_id or '')
                        and _snapshot(current)['status'] in ACTIVE):
                    return _snapshot(current)
            # Keep the newest result per vendor; bounded global retention.
            for old in list(rows):
                if (rows[old]['vendor_id'] == vendor_id
                        and str(rows[old].get('key_id') or '') == str(key_id or '')
                        and str(rows[old].get('account_id') or '') == str(account_id or '')):
                    del rows[old]
            while len(rows) >= 100:
                expired = next((key for key, value in rows.items() if _snapshot(value)['status'] not in ACTIVE), None)
                if expired is None:
                    raise ValueError('browser_busy')
                del rows[expired]
            rows[ident] = row
        return row
    except Exception:
        raise


EXTENSION_STATUSES = ACTIVE | {'success', 'done', 'failed', 'unverified', 'cancelled'}


def extension_update(ident, payload):
    """Accept bounded status from the locally installed Chrome bridge."""
    if not isinstance(payload, dict) or not isinstance(payload.get('status'), str) or payload['status'] not in EXTENSION_STATUSES:
        return None
    completed = None
    with data.edit_kv_payload(STORE, {}) as rows:
        row = rows.get(ident)
        if row is None or row['status'] not in ACTIVE:
            return None
        status = payload['status']
        if row.get('cancel_requested') and status != 'cancelled' and not row.get('clicked'):
            return None
        clicked = bool(payload.get('clicked', False) or row.get('clicked', False))
        if status == 'success' and not clicked:
            return None
        if row.get('clicked') and status in {'queued', 'needs_permission', 'opening', 'waiting_button', 'needs_login', 'needs_captcha'}:
            status = 'verifying'
        row.update(status=status, code=str(payload.get('code') or status)[:48], clicked=clicked,
                   heartbeat=time.time())
        if status not in ACTIVE:
            row['finished_at'] = _now()
            date = _today()
            row['date'] = date
            completed = (row['vendor_id'], row.get('key_id') or '', row.get('account_id') or '', date,
                         status, row['code'], row.get('method') or 'browser')
        result = _snapshot(row)
    if completed:
        vendor_id, key_id, account_id, date, status, code, method = completed
        entry = {'status': status, 'error': '' if status in ('success', 'done') else code, 'ts': _now(), 'method': method}
        if account_id:
            # Lock/read-only can change while a browser is running. Keep the
            # terminal job result, but never force a vault/history write then.
            if data.secrets_unlocked() and not data.is_read_only():
                data.record_checkin_account(vendor_id, account_id, date, entry)
        elif key_id:
            data.record_key_checkin(vendor_id, key_id, date, entry)
        else:
            data.record_checkin(vendor_id, date, entry)
    return result

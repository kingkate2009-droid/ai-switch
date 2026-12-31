"""Read-only metadata adapters for locally installed coding clients."""
from core.process_status import process_alive
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import base64

RECENT_SECONDS = 30 * 24 * 60 * 60
ACTIVE_SECONDS = 180
LIMIT = 500
_PROVIDER_CACHE = None
_PROVIDER_CACHE_STAMP = None


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def _connect(path):
    return sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=0.25)


def _opencode_tabs():
    """Return tab IDs only for live TUI processes' working directories."""
    tabs_path = Path.home() / '.local/state/opencode/latest/tui/tabs.json'
    try:
        state = json.loads(tabs_path.read_text(encoding='utf-8'))
        cwd_tabs = state.get('cwd') or {}
        processes = subprocess.run(['ps', '-ax', '-o', 'pid=,comm='], capture_output=True,
                                   text=True, timeout=2, check=False)
        pids = []
        for line in processes.stdout.splitlines():
            match = __import__('re').match(r'\s*(\d+)\s+(.+)', line)
            if match and Path(match.group(2)).name in ('opencode', 'opencode.exe'):
                pids.append(match.group(1))
        live_cwds = set()
        for pid in pids:
            result = subprocess.run(['/usr/sbin/lsof', '-a', '-p', pid, '-d', 'cwd', '-Fn'],
                                    capture_output=True, text=True, timeout=2, check=False)
            for line in result.stdout.splitlines():
                if line.startswith('n') and line[1:] in cwd_tabs:
                    live_cwds.add(line[1:])
        return {str(tab.get('sessionID')) for cwd in live_cwds
                for tab in (cwd_tabs.get(cwd) or {}).get('tabs', [])
                if isinstance(tab, dict) and tab.get('sessionID')}
    except (OSError, ValueError, subprocess.SubprocessError, TypeError):
        return set()


def _opencode_live_statuses():
    """Query OpenCode's live session states without starting its service."""
    service_file = Path.home() / '.local/state/opencode/service.json'
    try:
        service = json.loads(service_file.read_text(encoding='utf-8'))
        pid = int(service.get('pid') or 0)
        if not process_alive(pid):
            return {}
        url = str(service.get('url') or '').rstrip('/') + '/api/session/active'
        if not url.startswith('http://127.0.0.1:') and not url.startswith('http://localhost:'):
            return {}
        request = urllib.request.Request(url, headers={'Accept': 'application/json'})
        if service.get('password'):
            token = base64.b64encode(('opencode:' + str(service['password'])).encode()).decode()
            request.add_header('Authorization', 'Basic ' + token)
        with urllib.request.urlopen(request, timeout=2) as response:
            data = json.loads(response.read(1024 * 1024)).get('data') or {}
        if not isinstance(data, dict):
            return {}
        return {str(session_id): status for session_id, status in data.items()
                if isinstance(status, dict)}
    except (OSError, ValueError, subprocess.SubprocessError, TypeError, urllib.error.URLError):
        return {}


def _opencode_foreground_sessions():
    return {session_id for session_id, status in _opencode_live_statuses().items()
            if status.get('type') == 'running'}


def send_native_instruction(session_id, text, *, opener=urllib.request.urlopen):
    """Send one user instruction to a verified currently-open native session."""
    session_id = str(session_id or '').strip()
    text = str(text or '').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', session_id) or not text or len(text) > 12000:
        raise ValueError('invalid_instruction')
    rows = [item for item in native_sessions() if item.get('session_id') == session_id]
    if not rows:
        raise LookupError('session_not_open')
    session = rows[0]
    if session.get('source') != 'opencode':
        raise NotImplementedError('client_not_supported')
    service_file = Path.home() / '.local/state/opencode/service.json'
    try:
        service = json.loads(service_file.read_text(encoding='utf-8'))
        pid = int(service.get('pid') or 0)
        if not process_alive(pid):
            raise OSError('service_not_running')
        base = str(service.get('url') or '').rstrip('/')
        if not (base.startswith('http://127.0.0.1:') or base.startswith('http://localhost:')):
            raise OSError('invalid_service_address')
        url = base + '/api/session/' + urllib.parse.quote(session_id, safe='') + '/prompt'
        payload = json.dumps({'text': text}, ensure_ascii=False).encode('utf-8')
        request = urllib.request.Request(url, data=payload, method='POST', headers={
            'Accept':'application/json', 'Content-Type':'application/json'})
        if service.get('password'):
            token = base64.b64encode(('opencode:' + str(service['password'])).encode()).decode()
            request.add_header('Authorization', 'Basic ' + token)
        with opener(request, timeout=15) as response:
            status = int(response.status)
            raw = response.read(64 * 1024)
        if status != 200:
            raise RuntimeError('client_rejected_instruction')
        try:
            receipt = json.loads(raw)
            admitted = receipt.get('data') if isinstance(receipt, dict) else None
        except (ValueError, TypeError, UnicodeDecodeError):
            admitted = None
        # OpenCode's contract acknowledges a durably admitted inbox message.
        # Do not retain or expose receipt contents; they may include user text.
        if not isinstance(admitted, dict) or admitted.get('type') != 'user' or \
                admitted.get('sessionID') != session_id or not admitted.get('id'):
            raise RuntimeError('client_rejected_instruction')
        return {'session_id':session_id, 'client':'opencode', 'state':'accepted'}
    except urllib.error.HTTPError as exc:
        if exc.code == 409:
            raise RuntimeError('session_busy') from None
        if exc.code == 404:
            raise LookupError('session_not_found') from None
        raise RuntimeError('client_rejected_instruction') from None
    except (OSError, ValueError, TypeError, urllib.error.URLError) as exc:
        if isinstance(exc, ValueError) and str(exc) in ('invalid_instruction',):
            raise
        raise RuntimeError('client_unavailable') from None


def _vendor_key_index():
    """Resolve downstream provider IDs to safe AI Switch labels and IDs."""
    global _PROVIDER_CACHE, _PROVIDER_CACHE_STAMP
    try:
        from core.data import get_vendors, _doc_store_stamp
        stamp = _doc_store_stamp()
        if _PROVIDER_CACHE is not None and _PROVIDER_CACHE_STAMP == stamp:
            return _PROVIDER_CACHE
        from backends.codex_cli import _key_provider_id as codex_provider_id
        from backends.opencode import OpenCodeAdapter
        result = {}
        ambiguous = set()

        def add_unique(provider_id, identity):
            if not provider_id or provider_id in ambiguous:
                return
            existing = result.get(provider_id)
            if existing is not None and (existing['vendor_id'], existing['key_id']) != (
                    identity['vendor_id'], identity['key_id']):
                result.pop(provider_id, None)
                ambiguous.add(provider_id)
                return
            result[provider_id] = identity

        for vendor in get_vendors():
            for key in vendor.get('keys') or []:
                identity = {
                    'vendor_id': str(vendor.get('id') or ''),
                    'vendor_name': str(vendor.get('name') or vendor.get('provider') or '')[:160],
                    'key_id': str(key.get('id') or ''),
                    'key_name': str(key.get('name') or key.get('id') or '')[:100],
                }
                for provider_id in (codex_provider_id(vendor, key),
                                    OpenCodeAdapter._key_provider_id(vendor, key)):
                    add_unique(provider_id, identity)
                # Older OpenCode auth entries were keyed by provider/name
                # instead of the current per-vendor V2 ID. Resolve only a
                # unique computed alias from the synchronized inventory.
                import re
                key_slug = re.sub(r'[^a-zA-Z0-9._-]+', '-',
                                  str(key.get('name') or key.get('id') or 'key')).strip('-').lower()
                for base in (vendor.get('name'), vendor.get('provider')):
                    if base:
                        base_slug = re.sub(r'[^a-zA-Z0-9._-]+', '-', str(base)).strip('-').lower()
                        add_unique(base_slug + '-' + key_slug, identity)
        _PROVIDER_CACHE = result
        _PROVIDER_CACHE_STAMP = stamp
    except (ImportError, OSError, ValueError, TypeError):
        _PROVIDER_CACHE = _PROVIDER_CACHE or {}
    return _PROVIDER_CACHE


def _provider_identity(provider_id):
    index = _vendor_key_index()
    match = index.get(str(provider_id or ''))
    # OpenCode's legacy provider field sometimes carries vendor-name + key-name
    # slugs instead of the V2 per-key provider ID. Match only a unique exact slug.
    if match is None and provider_id:
        try:
            from backends.opencode import OpenCodeAdapter
            from core.data import get_vendors
            # Aliases colliding with a different provider ID are removed from
            # the safe index while building it, so no fuzzy/endpoint match is
            # needed here.
            match = None
        except (ImportError, OSError, ValueError, TypeError):
            pass
    return dict(match) if match else {}


def opencode_sessions(*, db_path=None, now=None, session_ids=None, foreground_ids=None):
    path = Path(db_path or os.environ.get('OPENCODE_DB') or
                Path.home() / '.local/share/opencode/opencode.db')
    if not path.is_file():
        return []
    now = time.time() if now is None else now
    try:
        with _connect(path) as db:
            columns = {row[1] for row in db.execute('PRAGMA table_info(session_v2)')}
            required = {'id', 'title', 'directory', 'model', 'time_created', 'time_updated'}
            if not required.issubset(columns):
                return []
            optional = lambda name: name if name in columns else f'NULL AS {name}'
            query = ('SELECT id,title,directory,model,time_created,time_updated,' +
                     ','.join(optional(k) for k in ('time_idle', 'idle_outcome', 'time_archived', 'permission')) +
                     ' FROM session_v2')
            rows = db.execute(query).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        return []
    visible_tabs = set(session_ids) if session_ids is not None else _opencode_tabs()
    live_statuses = _opencode_live_statuses() if foreground_ids is None else {
        str(session_id): {'type':'running'} for session_id in foreground_ids}
    foreground = {session_id for session_id, state in live_statuses.items()
                  if state.get('type') == 'running'}
    result = []
    for ident, title, directory, model, created, updated, idle, outcome, archived, permission in rows:
        if not ident or str(ident) not in visible_tabs or archived:
            continue
        updated_s = (updated or 0) / 1000
        model_info = {}
        try:
            parsed = json.loads(model or '{}')
            if isinstance(parsed, dict):
                model_info = {'model': str(parsed.get('id') or '')[:160],
                              'provider': str(parsed.get('providerID') or '')[:120]}
        except (ValueError, TypeError):
            pass
        running = str(ident) in foreground
        live_state = live_statuses.get(str(ident)) or {}
        waiting_confirmation = (live_state.get('type') in ('permission', 'waiting', 'pending') or
                                bool(live_state.get('permission') or live_state.get('pendingPermissions')))
        status = ('running' if running else 'waiting' if waiting_confirmation else
                  'interrupted' if outcome == 'interrupted' else 'open')
        provider_id = str(model_info.pop('provider', '') or '')
        result.append({
            'session_id': str(ident)[:128], 'backend': 'opencode', 'source': 'opencode',
            'title': str(title or 'OpenCode session')[:200],
            'directory': str(directory or '')[:400],
            'created_at': _iso((created or 0) / 1000), 'updated_at': _iso(updated_s),
            'status': status, 'active': True,
            'current_window': True,
            'stale': False, **model_info, **_provider_identity(provider_id),
        })
    return result


def _codex_locked_threads(codex_home):
    locks = codex_home / 'thread-writer-locks'
    if not locks.is_dir():
        return set()
    try:
        result = subprocess.run(['/usr/sbin/lsof', '-nP', '-u', str(os.environ.get('USER') or ''),
                                 '-c', 'codex', '-Fn'],
                                capture_output=True, text=True, timeout=3, check=False)
        return {Path(line[1:]).stem for line in result.stdout.splitlines()
                if line.startswith('n') and line.startswith('n' + str(locks) + '/')
                and line.endswith('.lock') and
                __import__('re').fullmatch(r'[0-9a-f]{8}-[0-9a-f-]{27}', Path(line[1:]).stem)}
    except (OSError, subprocess.SubprocessError):
        return set()


def codex_sessions(*, home=None, db_path=None, state_db_path=None, now=None, session_ids=None):
    codex_home = Path(home or os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    db_path = Path(db_path or codex_home / 'thread_history_1.sqlite')
    state_db_path = Path(state_db_path or codex_home / 'state_5.sqlite')
    now = time.time() if now is None else now
    active_turns, thread_meta = {}, {}
    locked = set(session_ids) if session_ids is not None else _codex_locked_threads(codex_home)
    if db_path.is_file():
        try:
            with _connect(db_path) as db:
                for thread_id, status, started in db.execute(
                        'SELECT thread_id,status,started_at FROM thread_turns WHERE started_at >= ?',
                        (int(now - 3 * 60 * 60),)):
                    if status == 'inProgress' and thread_id in locked:
                        active_turns[thread_id] = active_turns.get(thread_id, 0) + 1
        except (sqlite3.Error, OSError):
            active_turns = {}
    if state_db_path.is_file():
        try:
            with _connect(state_db_path) as db:
                columns = {r[1] for r in db.execute('PRAGMA table_info(threads)')}
                if {'id', 'thread_source', 'model_provider', 'archived'}.issubset(columns):
                    wanted = ['id', 'thread_source', 'model_provider', 'archived']
                    thread_meta = {row[0]: dict(zip(wanted[1:], row[1:]))
                                   for row in db.execute('SELECT ' + ','.join(wanted) + ' FROM threads')}
        except (sqlite3.Error, OSError):
            thread_meta = {}
    user_roots = {ident for ident in locked if (thread_meta.get(ident) or {}).get('thread_source') == 'user'
                  and not (thread_meta.get(ident) or {}).get('archived')}
    if session_ids is None:
        locked = user_roots | {ident for ident in locked
                               if (thread_meta.get(ident) or {}).get('thread_source') in ('subagent', 'guardian_review')}
    paths = sorted((codex_home / 'sessions').glob('*/*/*/rollout-*.jsonl'),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    result, seen = [], set()
    for path in paths:
        if len(result) >= LIMIT:
            break
        try:
            if now - path.stat().st_mtime > RECENT_SECONDS:
                break
            with path.open(encoding='utf-8') as stream:
                record = json.loads(stream.readline())
            payload = record.get('payload') or {}
            ident = str(payload.get('id') or payload.get('session_id') or '')
            if not ident or ident not in locked or ident in seen:
                continue
            seen.add(ident)
            cwd = payload.get('cwd')
            meta = thread_meta.get(ident) or {}
            parent = payload.get('parent_thread_id')
            source = payload.get('source')
            # Subagent rollout metadata identifies child work; keep it out of
            # the opened-session list and expose it through native_jobs instead.
            is_agent = bool(parent or meta.get('thread_source') in ('subagent', 'guardian_review'))
            if is_agent and session_ids is None:
                continue
            running = active_turns.get(ident, 0) > 0
            active = ident in user_roots if session_ids is None else ident in locked
            provider_id = payload.get('model_provider') or meta.get('model_provider') or ''
            result.append({
                'session_id': ident[:128], 'backend': 'codex_cli',
                'source': 'codex_agent' if is_agent else 'codex_cli',
                'title': 'Codex agent task' if is_agent else 'Codex session',
                'directory': str(cwd or '')[:400], 'created_at': record.get('timestamp'),
                'updated_at': _iso(path.stat().st_mtime),
                'status': 'running' if running else 'open', 'active': active,
                'current_window': active, 'is_agent': is_agent,
                'stale': False, 'parent_session_id': str(parent or '')[:128],
                'originator': str(payload.get('originator') or '')[:100],
                'source_detail': str(source if isinstance(source, str) else '')[:100],
                **_provider_identity(provider_id),
            })
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
    return result


def native_sessions():
    return sorted(opencode_sessions() + codex_sessions(),
                  key=lambda item: item.get('updated_at', ''), reverse=True)


def engine_inventory(adapters=None, sessions=None):
    """Return every registered backend with evidence-based monitoring coverage.

    Engine installation state is useful even when a client has no known local
    conversation store. Never synthesize a session to fill that gap.
    """
    if adapters is None:
        from backends import get_all
        adapters = get_all()
    if sessions is None:
        sessions = native_sessions()
    sessions_by_backend = {}
    for session in sessions:
        backend = str(session.get('backend') or '')
        if backend:
            if backend == 'codex_cli':
                backend = 'codex-cli'
            sessions_by_backend[backend] = sessions_by_backend.get(backend, 0) + 1
    native_backends = {'opencode', 'codex-cli'}
    result = []
    for name, adapter in sorted(adapters.items()):
        try:
            status = adapter.get_status() or {}
        except Exception:
            status = {}
        supported = name in native_backends
        result.append({
            'id': str(name),
            'name': str(getattr(adapter, 'display_name', name))[:120],
            'installed': bool(status.get('installed')),
            'running': bool(status.get('running')),
            'version': str(status.get('version') or '')[:80],
            'sessions': sessions_by_backend.get(name, 0),
            'session_observation': 'native' if supported else 'unavailable',
            'observation_note': 'native_session_store' if supported else 'no_session_adapter',
        })
    return result


def native_jobs(*, home=None, db_path=None, now=None):
    sessions = (_codex_agent_sessions(now=now) if home is None and db_path is None else [])
    result = []
    for session in sessions:
        if session['status'] != 'running' or session['source'] != 'codex_agent' or not session['active']:
            continue
        result.append({
                'id': session['session_id'], 'source': session['source'],
                'name': 'Codex agent turn',
                'task': session['title'],
                'model': session.get('model'), 'directory': session.get('directory'),
            'status': 'running', 'updated_at': session['updated_at'],
            'started_at': session['created_at'], 'progress': {}, 'controls': [],
            'vendor_id': session.get('vendor_id'), 'vendor_name': session.get('vendor_name'),
            'key_id': session.get('key_id'), 'key_name': session.get('key_name'),
        })
    return result


def _codex_agent_sessions(*, now=None):
    """Current locked child/reviewer threads, separate from opened user chats."""
    codex_home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    locked = _codex_locked_threads(codex_home)
    if not locked:
        return []
    # Feed the explicit current lock set to the safe metadata adapter, then
    # retain only non-user work here.
    sessions = codex_sessions(home=codex_home, now=now, session_ids=locked)
    return [session for session in sessions if session['source'] == 'codex_agent']

"""Safe agent activity registry and cooperative command mailbox."""
from copy import deepcopy
from datetime import datetime, timezone
import re
import time
import uuid

from core import data

STORE = 'monitoring_center_v1'
EVENT_LIMIT = 100
AGENT_LIMIT = 500
COMMAND_LIMIT = 20
STALE_AFTER = 180
ACTIVE = {'running', 'working', 'queued', 'waiting', 'blocked', 'ending'}
STATUSES = ACTIVE | {'interrupted', 'completed', 'failed', 'cancelled'}
TERMINAL = {'completed', 'failed', 'cancelled'}
IN_FLIGHT = {'pending', 'accepted'}
TRANSITIONS = {
    'queued': {'running', 'working', 'waiting', 'blocked', 'interrupted', 'failed', 'cancelled'},
    'running': {'working', 'waiting', 'blocked', 'interrupted', 'completed', 'failed', 'cancelled'},
    'working': {'running', 'waiting', 'blocked', 'interrupted', 'completed', 'failed', 'cancelled'},
    'waiting': {'running', 'working', 'blocked', 'interrupted', 'completed', 'failed', 'cancelled'},
    'blocked': {'running', 'working', 'waiting', 'interrupted', 'completed', 'failed', 'cancelled'},
    'interrupted': {'running', 'working', 'waiting', 'blocked', 'completed', 'failed', 'cancelled'},
    'ending': {'completed', 'failed', 'cancelled', 'interrupted'},
    'completed': set(), 'failed': set(), 'cancelled': set(),
}
ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,128}$')
SECRET_RE = re.compile(r'(?i)(bearer\s+)[A-Za-z0-9._~+/-]+=*|((?:api[_-]?key|token|secret|password)\s*[:=]\s*)[^\s,;]+')


def _now():
    return datetime.now(timezone.utc).isoformat()


def _sort_time(value):
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except ValueError:
            pass
    return 0.0


def _text(value, limit, field, *, required=False):
    if value is None:
        value = ''
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError('invalid_' + field)
    return SECRET_RE.sub(lambda match: (match.group(1) or match.group(2)) + '[redacted]', value.strip())


def _store():
    return data.load_kv_payload(STORE, {'agents': {}, 'commands': [], 'next_seq': 1})


def _view(agent, *, now=None):
    result = {k: v for k, v in agent.items() if k not in ('events', 'commands')}
    if result['status'] in ACTIVE and (now or time.time()) - result.get('heartbeat', 0) > STALE_AFTER:
        result['status'] = 'interrupted'
        result['stale'] = True
    result.pop('heartbeat', None)
    active = next((c for c in agent.get('commands', []) if c['state'] in IN_FLIGHT), None)
    result['active_command'] = dict(active) if active else None
    result['controls'] = _controls(result['status']) if not active else []
    return result


def _controls(status):
    controls = ['continue'] if status in ('waiting', 'blocked', 'interrupted') else []
    if (status in ACTIVE and status != 'ending') or status == 'interrupted':
        controls.append('end')
    return controls


def _event(agent, **event):
    agent.setdefault('events', []).append(event)
    agent['events'] = agent['events'][-EVENT_LIMIT:]


def list_agents(*, status=None, query=None):
    payload = _store()
    now = time.time()
    agents = [_view(a, now=now) for a in payload.get('agents', {}).values()]
    if status:
        agents = [a for a in agents if a['status'] == status]
    if query:
        needle = query.casefold()
        agents = [a for a in agents if needle in ' '.join((a.get('name', ''), a.get('task', ''),
                                                             a.get('backend', ''), a.get('model', ''))).casefold()]
    return sorted(agents, key=lambda a: a.get('updated_at', ''), reverse=True)


def get_agent(agent_id):
    agent = _store().get('agents', {}).get(agent_id)
    if not agent:
        return None
    result = _view(agent)
    result['events'] = deepcopy(agent.get('events', [])[-EVENT_LIMIT:])
    result['commands'] = deepcopy(agent.get('commands', [])[-COMMAND_LIMIT:])
    return result


def upsert_agent(agent_id, payload):
    if not isinstance(payload, dict):
        raise ValueError('invalid_body')
    agent_id = _text(agent_id or payload.get('id') or uuid.uuid4().hex, 128, 'id', required=True)
    if not ID_RE.fullmatch(agent_id):
        raise ValueError('invalid_id')
    if 'status' in payload and (not isinstance(payload['status'], str) or payload['status'] not in STATUSES):
        raise ValueError('invalid_status')
    now = time.time()
    with data.edit_kv_payload(STORE, {'agents': {}, 'commands': [], 'next_seq': 1}) as db:
        agents = db.setdefault('agents', {})
        current = agents.get(agent_id)
        if current is None and len(agents) >= AGENT_LIMIT:
            raise OverflowError('agent_capacity')
        if current is None:
            current = {'id': agent_id, 'created_at': _now(), 'events': [], 'commands': []}
        previous = current.get('status')
        status = payload.get('status', previous or 'working')
        effective_previous = _view(current)['status'] if current.get('status') in ACTIVE else previous
        if previous is not None and status != previous and status not in TRANSITIONS.get(effective_previous, set()):
            raise RuntimeError('invalid_transition')
        fields = {
            'name': _text(payload.get('name', current.get('name', agent_id)), 120, 'name', required=True),
            'backend': _text(payload.get('backend', current.get('backend', 'external')), 120, 'backend'),
            'model': _text(payload.get('model', current.get('model', '')), 160, 'model'),
            'task': _text(payload.get('task', current.get('task', '')), 500, 'task'),
            'progress': _text(payload.get('progress', current.get('progress', '')), 500, 'progress'),
        }
        if 'vendor_id' in payload or 'key_id' in payload:
            vendor_id = str(payload.get('vendor_id') or '')[:100]
            key_id = str(payload.get('key_id') or '')[:100]
            vendor_name, key_name = _vendor_key_labels(vendor_id, key_id)
            fields.update(vendor_id=vendor_id if vendor_name else '', vendor_name=vendor_name,
                          key_id=key_id if key_name else '', key_name=key_name)
        changed = any(current.get(k) != v for k, v in fields.items())
        current.update(
            **fields,
            status=status, heartbeat=now, updated_at=_now())
        if status in ('running', 'working'):
            for command in current.get('commands', []):
                if command['command'] == 'continue' and command['state'] == 'accepted':
                    command.update(state='completed', updated_at=current['updated_at'])
                    _event(current, at=command['updated_at'], type='command', command='continue', state='completed')
        if previous != status or changed or current.get('events') == []:
            event = {'at': current['updated_at'], 'type': 'status', 'status': status}
            if changed:
                event['progress'] = current['progress']
            _event(current, **event)
        if status in TERMINAL:
            for cmd in current.get('commands', []):
                if cmd['state'] in IN_FLIGHT:
                    ended = cmd['state'] == 'accepted' and cmd['command'] == 'end'
                    cmd.update(state='completed' if ended else 'expired',
                               updated_at=current['updated_at'])
                    _event(current, at=cmd['updated_at'], type='command', command=cmd['command'], state=cmd['state'])
        agents[agent_id] = current
        return _view(deepcopy(current))


def command_agent(agent_id, command):
    if command not in ('continue', 'end'):
        raise ValueError('unsupported_command')
    with data.edit_kv_payload(STORE, {'agents': {}, 'commands': [], 'next_seq': 1}) as db:
        agent = db.setdefault('agents', {}).get(agent_id)
        if not agent:
            return None
        status = _view(agent)['status']
        active = next((c for c in agent.get('commands', []) if c['state'] in IN_FLIGHT), None)
        if active and active['command'] == command and status not in TERMINAL:
            return deepcopy(active)
        if active or command not in _controls(status):
            raise RuntimeError('invalid_transition')
        seq = db.setdefault('next_seq', 1)
        db['next_seq'] = seq + 1
        item = {'id': uuid.uuid4().hex, 'seq': seq, 'command': command,
                'state': 'pending', 'prior_status': status, 'created_at': _now()}
        agent.setdefault('commands', []).append(item)
        agent['commands'] = agent['commands'][-COMMAND_LIMIT:]
        _event(agent, at=item['created_at'], type='command', command=command, state='pending')
        agent['updated_at'] = item['created_at']
        return deepcopy(item)


def pending_commands(agent_id, after=0):
    agent = _store().get('agents', {}).get(agent_id)
    if not agent:
        return None
    return [deepcopy(c) for c in agent.get('commands', []) if c['seq'] > after and c['state'] == 'pending']


def acknowledge(agent_id, command_id, state):
    if state not in ('accepted', 'completed', 'rejected'):
        raise ValueError('invalid_command_state')
    with data.edit_kv_payload(STORE, {'agents': {}, 'commands': [], 'next_seq': 1}) as db:
        agent = db.setdefault('agents', {}).get(agent_id)
        if not agent:
            return None
        command = next((c for c in agent.get('commands', []) if c['id'] == command_id), None)
        if not command:
            return None
        if state == command['state']:
            return deepcopy(command)
        allowed_command_states = {
            'pending': {'accepted', 'completed', 'rejected'},
            'accepted': {'completed', 'rejected'},
            'completed': set(), 'rejected': set(),
        }
        prior_command_state = command['state']
        if state not in allowed_command_states.get(prior_command_state, set()):
            raise RuntimeError('invalid_transition')
        command['state'] = state
        command['updated_at'] = _now()
        agent['updated_at'] = command['updated_at']
        if state == 'accepted':
            agent['heartbeat'] = time.time()
        if state == 'accepted' and command['command'] == 'end':
            command['prior_status'] = agent['status']
            agent['status'] = 'ending'
        elif (state == 'rejected' and prior_command_state == 'accepted'
              and command['command'] == 'end' and agent['status'] == 'ending'):
            agent['status'] = command.get('prior_status', 'interrupted')
            agent['heartbeat'] = time.time()
        _event(agent, at=command['updated_at'], type='command', command=command['command'], state=state)
        return deepcopy(command)


def internal_jobs():
    """Return safe, normalized views of in-process quality and browser jobs."""
    result = []
    try:
        from core import quality_jobs
        for job in quality_jobs.list_jobs():
            progress = job.get('progress') or {}
            status = job.get('status')
            result.append({'id': job['id'], 'source': 'quality', 'name': 'Model quality evaluation',
                           'task': job.get('model') or 'Key evaluation', 'status': status,
                           'vendor': _vendor_key_labels(job.get('vendor_id'), job.get('key_id'))[0],
                           'key': _vendor_key_labels(job.get('vendor_id'), job.get('key_id'))[1],
                           'updated_at': job.get('finished_at') or job.get('started_at'),
                           'started_at': job.get('started_at'), 'progress': {
                               k: progress[k] for k in ('phase', 'completed', 'total') if k in progress
                            }, 'controls': ['end'] if job.get('status') == 'running' else []})
    except (ImportError, AttributeError):
        pass
    from core.browser_checkin import jobs as browser_jobs
    for job in browser_jobs():
        status = job.get('status')
        if status in ('waiting_button', 'needs_login', 'needs_captcha'):
            status = 'waiting'
        elif status == 'unverified':
            status = 'interrupted'
        elif status in ('success', 'done'):
            status = 'completed'
        elif status in ('opening', 'verifying'):
            status = 'running'
        result.append({'id': job['id'], 'source': 'browser_checkin', 'name': 'Browser check-in',
                       'task': 'Vendor ' + str(job.get('vendor_id', '')), 'status': status,
                       'updated_at': job.get('finished_at') or job.get('started_at'),
                       'started_at': job.get('started_at'), 'progress': {'clicked': bool(job.get('clicked'))},
                         'controls': ['end'] if job.get('status') in ('queued', 'opening', 'waiting_button',
                                                                        'needs_login', 'needs_captcha', 'verifying') else []})
    try:
        from core.native_monitoring import native_jobs
        result.extend(native_jobs())
    except (ImportError, OSError):
        pass
    return result


def _vendor_key_labels(vendor_id, key_id):
    vendor = data.get_vendor(str(vendor_id or '')) if vendor_id else None
    if not vendor:
        return '', ''
    key = next((row for row in vendor.get('keys', []) if str(row.get('id')) == str(key_id)), None)
    return (str(vendor.get('name') or vendor.get('provider') or vendor_id)[:120],
            str(key.get('name') or key_id)[:120] if key else '')


def monitor_items(*, status=None, query=None, include_history=False):
    """Unified safe list of internal cancellable jobs and external agents."""
    items = internal_jobs()
    if not include_history:
        items = [item for item in items
                 if item.get('status') not in {'completed', 'failed', 'cancelled', 'interrupted'}]
    for agent in list_agents():
        items.append({**agent, 'source': 'external_agent'})
    if status:
        matching = {'running': {'running', 'working'}, 'waiting': {'waiting', 'blocked'}}
        items = [item for item in items if item.get('status') in matching.get(status, {status})]
    if query:
        needle = query.casefold()
        items = [item for item in items if needle in ' '.join(str(item.get(k) or '')
                 for k in ('name', 'task', 'source', 'backend', 'model')).casefold()]
    return sorted(items, key=lambda item: _sort_time(item.get('updated_at')), reverse=True)

"""Named local gateway selections with one durable, reversible active switch."""
import copy
import hashlib
import json
import os
import uuid

import backends
from core import data, gateway_sync as sync

STORE = 'tool_profiles_v1'


class Conflict(ValueError):
    pass


def _load():
    return data.load_kv_payload(STORE, {'revision': 0, 'profiles': {}})


def owns(name):
    return name in _load().get('before', {})


def _commit(state):
    with data.edit_kv_payload(STORE, {'revision': 0}) as stored:
        if stored['revision'] != state['revision']:
            raise Conflict('stale_preview')
        state['revision'] += 1
        stored.clear()
        stored.update(state)


def _tool(name):
    adapter = backends.get(name)
    if (name not in sync.TOOL_PROTOCOLS or not adapter or not adapter.is_installed()
            or data.get_backend_config(name).get('disabled')):
        raise ValueError('tool_unavailable')
    return adapter


def catalog():
    from core import gateway
    state = _load()
    tools = {}
    groups, eligibility = gateway.groups(), {}
    for name in sorted(sync.TOOL_PROTOCOLS):
        if not groups:
            break
        if not backends.get(name):
            continue
        options = sync.choices(name, group_snapshot=groups, eligibility=eligibility)
        if not options:
            continue
        try:
            _tool(name)
        except ValueError:
            continue
        tools[name] = options
    return dict(revision=state['revision'], profiles=state['profiles'], tools=tools,
                active=state.get('active'), recovery=bool(state.get('pending')))


def _target(group_id):
    port = int(os.environ.get('AI_SWITCH_PORT', '8787'))
    return {'mode': 'gateway', 'base_url': f'http://127.0.0.1:{port}',
            'group_ids': [group_id], 'default_group_id': group_id}


def _fingerprint(adapter):
    result = {}
    for path, _, _ in sync._documents(adapter):
        if path.is_symlink() or path.parent.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError('invalid_file')
        result[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
    if not result:
        raise ValueError('tool_unavailable')
    return result


def _prepare(state, ident):
    recovery = state.get('pending')
    if recovery and ident is not None:
        raise Conflict('restore_required')
    if ident is None:
        if not state.get('before'):
            raise ValueError('nothing_to_restore')
        targets = state['before']
    else:
        profile = state['profiles'].get(ident)
        if not profile:
            raise ValueError('unknown_profile')
        targets = {name: _target(gid) for name, gid in profile['groups'].items()}
        if state.get('before') and set(targets) != set(state['before']):
            raise Conflict('restore_required')
    rows, current, files = {}, {}, {}
    for name, raw in sorted(targets.items()):
        adapter = _tool(name)
        source = data.get_backend_config(name).get('gateway_sync')
        current[name] = copy.deepcopy(source)
        if state.get('active'):
            expected = state['applied'][name]
            if source != expected and not (recovery and source == recovery['targets'][name]):
                raise Conflict('configuration_changed')
        elif recovery and source not in (state['before'][name], recovery['targets'][name]):
            raise Conflict('configuration_changed')
        files[name] = _fingerprint(adapter)
        rows[name] = sync.plan(name, raw or {'mode': 'direct'})
        if ident is not None:
            sync.plan(name, source or {'mode': 'direct'})  # must be reversible
    digest = hashlib.sha256(json.dumps([state['revision'], ident, rows, current, files],
                                      sort_keys=True).encode()).hexdigest()
    return targets, rows, current, files, digest


def _save_modes(targets, expected):
    # Only change the selected sync modes. Do not replay entire backend
    # records (last push, direct vendor preferences or header templates).
    with data._DATA_LOCK:
        doc = data._load_data()
        configs = dict(doc.get('backends') or {})
        for name, raw in targets.items():
            cfg = dict(configs.get(name) or {})
            if cfg.get('gateway_sync') != expected[name] or cfg.get('disabled'):
                raise Conflict('configuration_changed')
            if raw is None:
                cfg.pop('gateway_sync', None)
            else:
                cfg['gateway_sync'] = raw
            configs[name] = cfg
        data._save_data_core(dict(doc, backends=configs))


def _switch(state, ident, token):
    targets, rows, current, files, digest = _prepare(state, ident)
    if not token or token != digest:
        raise Conflict('stale_preview')
    previous = copy.deepcopy(state)
    state.setdefault('before', current)
    state['pending'] = {'targets': targets}
    _commit(state)  # durable before the first file write, even across restart
    touched = []
    modes_saved = False
    try:
        for name, row in rows.items():
            adapter = _tool(name)
            if _fingerprint(adapter) != files[name]:
                raise Conflict('configuration_changed')
            touched.append(name)
            sync.apply(adapter, row)
        _save_modes(targets, current)
        modes_saved = True
        if ident is None:
            for key in ('before', 'active', 'applied'):
                state.pop(key, None)
        else:
            state.update(active=ident, applied=targets)
        state.pop('pending')
        _commit(state)
    except Exception:
        if ident is not None:
            try:
                for name in reversed(touched):
                    sync.apply(_tool(name), sync.plan(name, current[name] or {'mode': 'direct'}))
                if modes_saved:
                    _save_modes(current, targets)
                previous['revision'] += 1
                _commit(previous)
            except Exception:
                raise Conflict('restore_required') from None
            raise Conflict('rolled_back') from None
        raise Conflict('restore_required') from None
    return {'revision': state['revision'], 'active': ident}


def change(body):
    if not isinstance(body, dict) or type(body.get('revision')) is not int:
        raise ValueError('invalid_profile')
    if not backends._reconcile_lock.acquire(blocking=False):
        raise Conflict('sync_busy')
    try:
        state = _load()
        if state['revision'] != body['revision']:
            raise Conflict('stale_preview')
        action, ident = body.get('action'), body.get('id')
        if ident is not None and not isinstance(ident, str):
            raise ValueError('invalid_profile')
        if action == 'preview':
            _, rows, _, _, token = _prepare(state, ident)
            return {'tools': rows, 'token': token}
        if action == 'apply' and body.get('confirmed') is True:
            return _switch(state, ident, body.get('token'))
        if state.get('pending'):
            raise Conflict('restore_required')
        if action == 'save':
            label, groups = body.get('name'), body.get('groups')
            if (not isinstance(label, str) or not 1 <= len(label.strip()) <= 80
                    or not isinstance(groups, dict) or not groups or len(groups) > len(sync.TOOL_PROTOCOLS)
                    or any(p['name'] == label.strip() for p in state['profiles'].values())):
                raise ValueError('invalid_profile')
            for name, gid in groups.items():
                _tool(name)
                sync.plan(name, _target(gid))
            ident = uuid.uuid4().hex
            state['profiles'][ident] = {'name': label.strip(), 'groups': groups}
        elif action == 'delete' and ident in state['profiles'] and ident != state.get('active'):
            del state['profiles'][ident]
        else:
            raise ValueError('invalid_profile')
        _commit(state)
        return {'id': ident, 'revision': state['revision']}
    finally:
        backends._reconcile_lock.release()

"""Offline catalog of immutable, data-only Chat parameter plugins."""
import hashlib
import json
import re

from core import data, gateway

STORE = 'gateway_parameter_plugins_v1'
FIELDS = {'temperature': 2, 'top_p': 1}


def _valid_parameters(values):
    return (isinstance(values, dict) and not values.keys() - FIELDS.keys()
            and all(type(v) in (int, float) and 0 <= v <= FIELDS[k] for k, v in values.items()))


def catalog():
    return data.load_kv_payload(STORE, {'revision': 0, 'packages': {}, 'bindings': {}})


def inspect(package):
    if (not isinstance(package, dict) or set(package) != {'name', 'version', 'permissions', 'defaults'}
            or not isinstance(package['name'], str) or not re.fullmatch('[a-z][a-z0-9-]{0,47}', package['name'])
            or not isinstance(package['version'], str) or not re.fullmatch(r'(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}', package['version'])):
        raise ValueError('invalid_manifest')
    defaults = package['defaults']
    if (not defaults or not _valid_parameters(defaults)
            or package['permissions'] != sorted('chat.default.' + k for k in defaults)):
        raise ValueError('permission_denied')
    digest = hashlib.sha256(json.dumps(package, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return dict(id=package['name']+'@'+package['version'], sha256=digest, manifest=package)


def verified(state, ident):
    row = state['packages'].get(ident)
    if not row or inspect(row['manifest']) != row or row['id'] != ident:
        raise ValueError('package_mismatch')
    return row


def change(body):
    if not isinstance(body, dict) or type(body.get('revision')) is not int:
        raise ValueError('invalid_request')
    action = body.get('action')
    state = catalog()
    if body['revision'] != state['revision']:
        raise LookupError
    packages = state['packages']
    if action in ('inspect', 'preview', 'import'):
        row = inspect(body.get('manifest'))
        if action == 'inspect':
            return row
        if action == 'preview':
            before = body.get('parameters', {})
            if not _valid_parameters(before):
                raise ValueError('invalid_parameters')
            after, trace = _apply_defaults(row, before)
            return dict(before=before, after=after, **trace)
        if body.get('sha256') != row['sha256']:
            raise ValueError('package_mismatch')
        if row['id'] in packages or len(packages) >= 128:
            raise ValueError('version_locked')
        packages[row['id']] = row
    elif action in ('enable', 'disable', 'rollback'):
        gid = body.get('group_id')
        if not isinstance(gid, str):
            raise ValueError('missing_group')
        history = state['bindings'].get(gid, [])
        if action == 'disable':
            if not history:
                raise ValueError('missing_binding')
            binding = None
        else:
            group = next((g for g in gateway.groups() if g['id'] == gid), None)
            if not group or not group.get('enabled') or group['protocol'] != 'openai_chat' or group.get('allow_fusion'):
                raise ValueError('invalid_group')
            if action == 'rollback' and (len(history) < 2 or not history[1]):
                raise ValueError('no_previous_version')
            old = history[1] if action == 'rollback' else body
            if not isinstance(old.get('id'), str):
                raise ValueError('missing_package')
            row = verified(state, old['id'])
            binding = dict(id=row['id'], sha256=row['sha256'], permissions=row['manifest']['permissions'],
                           downstream_id=group['downstream_id'], model=gateway.exposed_model(group))
            if any(body.get(k) != v for k,v in binding.items()) or (action == 'rollback' and old != binding):
                raise ValueError('grant_mismatch')
        state['bindings'][gid] = [binding] + history[:9]
    else:
        raise ValueError('invalid_action')
    with data.edit_kv_payload(STORE, {'revision': 0}) as current:
        if current['revision'] != state['revision']:
            raise LookupError
        state['revision'] += 1
        current.update(state)
    return state


def apply(group, body):
    state = catalog()
    history = state['bindings'].get(group['id'])
    if not history or history[0] is None:
        return body, None
    grant = history[0]
    row = verified(state, grant['id'])
    if (grant['downstream_id'] != group['downstream_id'] or grant['model'] != gateway.exposed_model(group)
            or grant['sha256'] != row['sha256'] or group.get('allow_fusion')
            or grant['permissions'] != row['manifest']['permissions']):
        raise ValueError('grant_mismatch')
    return _apply_defaults(row, body)


def _apply_defaults(row, body):
    defaults = {k:v for k,v in row['manifest']['defaults'].items() if k not in body}
    return {**defaults, **body}, dict(id=row['id'], sha256=row['sha256'], fields=sorted(defaults))

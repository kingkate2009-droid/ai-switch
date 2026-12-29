"""One versioned, opt-in public text gateway alias, pinned to a group ID."""
from core import data, downstream, gateway

STORE = 'gateway_alias_v1'


def history():
    return data.load_kv_payload(STORE, [])


def validate(rule):
    if (not isinstance(rule, dict) or set(rule) != {'alias', 'group_id', 'enabled'}
            or not gateway.valid_client_model(rule['alias']) or type(rule['enabled']) is not bool
            or not isinstance(rule['group_id'], str)):
        raise ValueError('invalid_rule')
    groups = gateway.groups()
    target = next((g for g in groups if g['id'] == rule['group_id']), None)
    if not target or not target['enabled'] or target['protocol'] not in gateway.PROTOCOLS:
        raise ValueError('invalid_target')
    owner = target['downstream_id']
    d = downstream.get_downstream_key(owner)
    if not d or not d.get('enabled', True):
        raise ValueError('invalid_target')
    if (any(rule['alias'] in r.get('models', []) for r in d.get('routes', [])) or
            any(g['downstream_id'] == owner and rule['alias'] in (g['name'], gateway.exposed_model(g)) for g in groups)):
        raise ValueError('alias_conflict')
    return dict(rule, downstream_id=owner, protocol=target['protocol'], target=gateway.exposed_model(target))


def change(body):
    if not isinstance(body, dict) or type(body.get('revision')) is not int:
        raise ValueError('invalid_rule')
    rows = history()
    revision = rows[0]['revision'] if rows else 0
    if revision != body['revision']:
        raise LookupError('stale_revision')
    action = body.get('action')
    if action in ('preview', 'save') and set(body) == {'revision', 'action', 'rule'}:
        item = validate(body['rule'])
        if action == 'preview':
            return item
    elif action in ('disable', 'enable', 'rollback') and set(body) == {'revision', 'action'}:
        index = int(action == 'rollback')
        if len(rows) <= index:
            raise ValueError('invalid_revision')
        item = dict(rows[index])
        del item['revision']
        if action != 'rollback':
            item['enabled'] = action == 'enable'
        if item['enabled'] and validate({k: item[k] for k in ('alias','enabled','group_id')}) != item:
            raise ValueError('invalid_target')
    else:
        raise ValueError('invalid_rule')
    item['revision'] = revision + 1
    with data.edit_kv_payload(STORE, []) as current:
        if current != rows:
            raise LookupError('stale_revision')
        current[:] = [item] + rows[:19]
    return item


def match(owner, model, protocol):
    rows = history()
    if rows:
        rule = rows[0]
        if (rule['enabled'] and rule['alias'] == model and rule['protocol'] == protocol
                and rule['downstream_id'] == str(owner['id'])
                and not any(model in r.get('models', []) for r in owner.get('routes', []))):
            return rule

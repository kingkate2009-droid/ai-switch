import pytest

from app import app
from core import data, gateway as gw, gateway_plugins as plugins
from test_gateway import inventory, group, run, Upstream


def manifest(version='1.0.0', temperature=0.4):
    return dict(name='example', version=version, permissions=['chat.default.temperature'],
                defaults={'temperature':temperature})


def post(action, status=200, **args):
    body = dict(revision=plugins.catalog()['revision'], action=action)
    body.update(args)
    r = app.test_client().post('/api/gateway/plugins', json=body)
    assert r.status_code == status, r.json
    return r.json


@pytest.mark.parametrize('change', [dict(script='invalid'),dict(version='latest'),dict(permissions=[]),
                                    dict(defaults={'temperature':3}),dict(defaults={'url':'invalid'}),
                                    dict(permissions=['filesystem']),dict(defaults={'model':'other'})])
def test_reject_non_declarative_manifest(inventory, change):
    post('inspect', 400, manifest=manifest() | change)
    assert not plugins.catalog()['packages']


def test_preview_uses_defaults_without_import_or_binding(inventory):
    before = plugins.catalog()
    package = manifest()
    package['permissions'].append('chat.default.top_p')
    package['defaults']['top_p'] = 0.6
    result = post('preview', manifest=package, parameters={'temperature':0})
    assert result['fields'] == ['top_p'] and result['before'] == {'temperature':0}
    assert result['after'] == {'temperature':0, 'top_p':0.6}
    assert post('preview', manifest=package)['after'] == package['defaults']
    for sample in ({'messages':['private']}, {'temperature':True}, {'top_p':2}, None):
        assert post('preview', 400, manifest=package, parameters=sample) == {'error':'invalid_parameters'}
    assert plugins.catalog() == before


def install(g, package):
    row = post('inspect', manifest=package)
    post('import', manifest=package, sha256=row['sha256'])
    return dict(group_id=g['id'], model=g['name'], downstream_id=g['downstream_id'],
                id=row['id'], sha256=row['sha256'], permissions=package['permissions'])


def test_immutable_plugin_versions_grants_and_rollback(inventory):
    g = group()
    first = install(g, manifest())
    post('enable', 409, **first, revision=0)
    post('enable', 400, **(first | dict(permissions=[])))
    post('import', 400, manifest=manifest(), sha256=first['sha256'])
    post('enable', **first)
    second = install(g, manifest('2.0.0', 0.8))
    post('enable', **second)
    sent = []
    def request(**extra):
        body = dict(model=g['name'],messages=[dict(role='user',content='hi')],**extra)
        r = run(inventory[0], lambda m,p,*a: sent.append(p.get('temperature')) or Upstream(),body=body)
        assert r.status_code == 200
    request()
    request(temperature=0)
    post('rollback', **first)
    request()
    assert gw.traces()[0]['plugin']['sha256'] == first['sha256']
    post('disable', group_id=g['id'])
    request()
    assert sent == [0.8,0,0.4,None]


def test_invalid_grant_or_modified_manifest_blocks_send(inventory):
    g = group()
    grant = install(g, manifest())
    post('enable', **grant)
    with data.edit_kv_payload(plugins.STORE, {}) as state:
        state['packages'][grant['id']]['manifest']['defaults']['temperature'] = 1
    r = run(inventory[0],lambda *a: pytest.fail('unverified plugin'))
    assert r[1] == 503

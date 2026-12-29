import json
from concurrent.futures import ThreadPoolExecutor

from app import app
from core import gateway, gateway_alias
from test_gateway import inventory, group, Upstream


URL = '/api/gateway/alias'


def test_alias_lifecycle_and_dispatch(inventory):
    owner = inventory[0]
    target = group(daily_budget={'requests': 1})
    client = app.test_client()
    rule = dict(alias='fast', group_id=target['id'], enabled=False)
    def post(action, revision, **extra):
        return client.post(URL, json=dict(action=action, revision=revision, **extra))
    for bad in (dict(alias='alpha'), dict(alias='coding-main'), dict(url='other'), dict(enabled=1)):
        assert post('save', 0, rule=rule | bad).status_code == 400
    assert post('preview', 0, rule=rule).json['target'] == 'coding-main'
    assert client.get(URL).json['history'] == []
    assert post('save', 0, rule=rule).json['revision'] == 1
    assert post('enable', 1).json['enabled']
    assert post('disable', 1).status_code == 409
    assert post('disable', 2).json['enabled'] is False
    assert post('rollback', 3).json['enabled']
    calls = []
    def send(m, payload, *args):
        calls.append(payload['model'])
        return Upstream()
    body = dict(model='fast', messages=[dict(role='user',content='private text')])
    def request(d):
        with app.test_request_context():
            return gateway.dispatch(d, body, 'openai_chat', '', send, lambda *a: None, client_source='public_api')
    assert request(dict(owner, id='other')).status_code == 404
    assert request(dict(owner, routes=[])).status_code == 404
    assert request(owner).status_code == 200
    trace = gateway.traces()[0]
    assert trace['alias_revision'] == 4 and trace['requested_model'] == body['model'] == 'fast'
    assert 'private' not in json.dumps(trace)
    assert request(owner).status_code == 429
    assert calls == ['alpha']


def test_alias_concurrent_save(inventory):
    target = group()
    def save(name):
        return app.test_client().post(URL, json=dict(action='save', revision=0,
            rule=dict(alias=name, group_id=target['id'], enabled=False))).status_code
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(save, ['one', 'two'])) == [200, 409]
    assert len(gateway_alias.history()) == 1

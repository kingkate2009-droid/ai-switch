from isolation import assert_output_file
import json

import pytest

from backends.zcode import ZCodeAdapter
from core import data, gateway_sync as sync
from test_gateway import inventory


@pytest.fixture
def profile(tmp_path, monkeypatch, inventory):
    path = tmp_path / 'provider_config.json'
    monkeypatch.setenv('ZCODE_PERSONAL_PROVIDER_CONFIG_FILE', str(path))
    adapter = ZCodeAdapter()
    monkeypatch.setattr(adapter, 'is_installed', lambda: True)
    inventory[0]['api_key'] = 'fixture-downstream'
    config = {'providerConfigRules': {'providerRules': [{'providerId': 'user', 'config': {'extra': True}}]},
              'modelConfigRules': {'providerModelRules': [], 'manualProviderModelRules': []},
              'defaultModelSelection': {'providerId': 'user', 'modelId': 'old', 'options': {'level': 'high'}}}
    initial = dict(schemaVersion=1, config=config)
    path.write_text(json.dumps(initial))
    return adapter, path, initial


@pytest.mark.parametrize('protocol,wire', [('openai_chat','openai-chat-completions'),
                         ('openai_responses','openai-responses'),('anthropic_messages','anthropic-messages')])
def test_zcode_sync_and_restore(profile, inventory, protocol, wire):
    adapter, path, initial = profile
    target = dict(mode='gateway', model_target=dict(downstream_id='d', model='beta', protocol=protocol))
    assert 'fixture-downstream' not in json.dumps(sync.plan('zcode', target))
    data.save_backend_config('zcode', {'gateway_sync':target})
    adapter.reconcile()
    cfg = json.loads(path.read_text())['config']
    user, gateway = cfg['providerConfigRules']['providerRules']
    assert user == initial['config']['providerConfigRules']['providerRules'][0]
    assert cfg['defaultModelSelection'] == {'providerId':gateway['providerId'], 'modelId':'beta'}
    assert gateway['config']['api'] == {'type':wire, 'baseUrl':'http://127.0.0.1:8787/v1'}
    assert gateway['config']['access'] == {'type':'api-key','apiKey':'fixture-downstream'}
    assert gateway['config']['personalModelIds'] == ['beta']
    adapter.reconcile()
    backup, = path.parent.glob('*.bak')
    assert json.loads(backup.read_text()) == initial
    for output in (backup,path):
        assert_output_file(output)
    inventory[0]['api_key'] = 'rotated'
    adapter.reconcile()
    assert 'rotated' in path.read_text() and 'fixture-downstream' not in path.read_text()
    edited = json.loads(path.read_text())
    edited['config']['providerConfigRules']['providerRules'].insert(0, {'providerId':'new'})
    path.write_text(json.dumps(edited))
    data.save_backend_config('zcode', {'gateway_sync':{'mode':'direct'}})
    adapter.reconcile()
    initial['config']['providerConfigRules']['providerRules'].insert(0, {'providerId':'new'})
    assert json.loads(path.read_text()) == initial


@pytest.mark.parametrize('change', ['occupied','duplicate','future','legacy','edited','redirect','missing'])
def test_zcode_conflict_no_write(profile, monkeypatch, change):
    adapter,path,doc = profile
    target = sync.plan('zcode', dict(mode='gateway', model_target=dict(downstream_id='d',model='beta',protocol='openai_chat')))
    rules = doc['config']['providerConfigRules']['providerRules']
    if change == 'occupied': rules.append({'providerId':sync.PREFIX})
    elif change == 'duplicate': rules.append(rules[0])
    elif change == 'future': doc['schemaVersion'] = 2
    elif change == 'legacy': doc = {'provider':{}}
    if change in ('occupied','duplicate','future','legacy'):
        path.write_text(json.dumps(doc))
    elif change == 'missing':
        path.unlink()
    else:
        sync.apply(adapter,target)
        if change == 'edited':
            changed = json.loads(path.read_text())
            changed['config']['providerConfigRules']['providerRules'][-1]['config']['api']['baseUrl'] = 'https://user.invalid'
            path.write_text(json.dumps(changed))
        else:
            other = path.with_name('other.json')
            other.write_text(json.dumps(doc))
            monkeypatch.setenv('ZCODE_PERSONAL_PROVIDER_CONFIG_FILE', str(other))
    def snapshot(): return {p:p.read_bytes() for p in path.parent.iterdir() if p.is_file()}
    before = snapshot()
    with pytest.raises(ValueError, match='ZCode'): sync.apply(adapter,target)
    assert snapshot() == before

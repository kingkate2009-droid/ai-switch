"""Exercise actual on-disk provider mirrors, never a running client or upstream."""
import json
from copy import deepcopy
from datetime import datetime, timezone

import pytest

import app as server
from backends.kimi_code import KimiCodeAdapter
from backends.opencode import OpenCodeAdapter
from core.model_efforts import model_reasoning


@pytest.fixture
def direct(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENCODE_CONFIG_DIR', str(tmp_path / 'config'))
    monkeypatch.setenv('OPENCODE_DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setenv('KIMI_CODE_HOME', str(tmp_path / 'kimi'))
    vendor = {'id': 'v', 'name': 'fixture', 'provider': 'relay', 'endpoint_type': 'openai_chat',
              'api_url': 'https://example.invalid/v1', 'headers': {'User-Agent': 'fixture'}}
    key = {'id': 'k', 'api_key': 'synthetic', 'skip_health_monitoring': True,
           'models': ['gpt-6.3-astra', 'gpt-5.4', 'kimi-k3', 'gpt-4o', 'private', 'custom'],
           'model_aliases': {'private': 'gpt-6.3-astra', 'gpt-6.3-astra': 'custom'},
           'model_metadata': {'custom': {'capabilities': {'reasoning': {
               'supported': True, 'effort': ['max', 'bogus', 'HIGH', 'high', {}, None],
               'headers': {'x': 'leak'}}}}}}
    return vendor, key


@pytest.mark.parametrize('mid,expected', [
    ('openai/gpt-6.3-astra', 'low medium high xhigh max'),
    ('gpt-6-luna', 'none low medium high xhigh max'),
    ('gpt-5.4-2026-03-05', 'none low medium high xhigh'),
    ('gpt-5.2-pro', 'medium high xhigh'),
    ('gpt-5.2-codex', 'low medium high xhigh'),
    ('gpt-5', 'minimal low medium high'), ('gpt-5.1', 'none low medium high'),
    ('anthropic/claude-opus-4.6', 'low medium high max'),
    ('claude-opus-4-7', 'low medium high xhigh max'),
    ('DeepSeek-V4.1-Flash', 'low high max'), ('glm-5.2', 'high max'),
    ('qwen4-max', 'none low high xhigh'), ('gemini-3-pro-preview', 'low high'),
    ('MiniMax-M4', 'low medium high xhigh max'), ('kimi-k3.1-pro', 'low high max'),
])
def test_catalog_efforts(mid, expected):
    assert model_reasoning({}, {}, mid)['effort'] == expected.split()


@pytest.mark.parametrize('mid', ['gpt-6.3-astra-dot', 'gpt-5.4-fake', 'gpt-7', 'claude-opus-4-6-thinking'])
def test_unknown_suffix_is_not_a_catalog_match(mid):
    assert model_reasoning({}, {}, mid) is None


@pytest.mark.parametrize('metadata,expected', [
    ({'capabilities': {'effort': {'supported': True, 'high': {'supported': True},
       'xhigh': {'supported': False}, 'max': {'supported': True}}}}, ['high', 'max']),
    ({'supported_reasoning_levels': [{'effort': 'xhigh'}, {'effort': 'medium'}]}, ['medium', 'xhigh']),
    ({'reasoning': True}, ['low', 'medium', 'high', 'xhigh', 'max']),
    ({'supported_reasoning_efforts': []}, []),
    ({'reasoning': False, 'support_efforts': ['max']}, []),
])
def test_explicit_capability_formats(metadata, expected):
    mid = 'gpt-6.3-astra'
    controls = model_reasoning({}, {'model_metadata': {mid: metadata}}, mid)
    assert controls.get('effort', []) == expected


def copy_response(monkeypatch, vendor, key, **query):
    monkeypatch.setattr(server, 'get_vendor', lambda vid: vendor)
    monkeypatch.setattr(server, 'get_key', lambda vid, kid: key)
    return server.app.test_client().get('/api/vendors/v/keys/k/opencode-config', query_string=query)


def copied_config(monkeypatch, vendor, key, **query):
    res = copy_response(monkeypatch, vendor, key, **query)
    assert res.status_code == 200
    assert res.cache_control.no_store
    return res.get_json()['config_text']


@pytest.mark.parametrize('protocol', ['openai_chat', 'openai_responses', 'openai'])
def test_upgrade_repeat_and_copy_match_sync(direct, monkeypatch, protocol):
    vendor, key = direct
    vendor['endpoint_type'] = protocol
    adapter = OpenCodeAdapter()
    pid = adapter._key_provider_id(vendor, key)
    old = adapter._build_provider_blocks(vendor, key, pid)
    for model in old[pid]['models'].values():
        model.pop('capabilities', None)
    manual = {'models': {'custom': {'variants': [{'id': 'manual'}]}}}
    adapter._save_config({'provider': old, 'providers': {'manual': manual}})

    def sync():
        config = adapter._load_config()
        config['provider'].update(adapter._build_provider_blocks(vendor, key, pid))
        adapter._save_config(config)
        assert adapter._config_path.read_bytes() == adapter._config_path.with_suffix('.json').read_bytes()
        return json.loads(adapter._config_path.read_text())['providers']

    native = sync()
    assert native == sync() and native['manual'] == manual
    models = native[pid]['models']
    astra = models['gpt-6.3-astra']
    assert astra['name'] == 'custom' and astra['modelID'] == 'gpt-6.3-astra'
    assert astra['capabilities']['reasoning']['effort'] == ['low', 'medium', 'high', 'xhigh', 'max']
    assert 'settings' not in astra and 'capabilities' not in models['private']
    assert models['custom']['capabilities']['reasoning'] == {'supported': True, 'effort': ['high', 'max']}
    assert models['gpt-4o']['capabilities']['reasoning'] == {'supported': False}
    assert native[pid]['settings']['headers'] == vendor['headers']
    snippet = copied_config(monkeypatch, vendor, key)
    pasted = json.loads('{"providers":{"existing":{},' + snippet + '}}')
    assert pasted['providers'] == {'existing': {}, pid: native[pid]}
    key['model_metadata']['gpt-6.3-astra'] = {'support_efforts': ['low', 'high']}
    assert sync()[pid]['models']['gpt-6.3-astra']['capabilities']['reasoning']['effort'] == ['low', 'high']
    vendor['thinking_disabled'] = True
    assert all(m['capabilities']['reasoning'] == {'supported': False} for m in sync()[pid]['models'].values())
    config = json.loads(adapter._config_path.read_text())
    config['providers'][pid]['models']['custom'] = manual['models']['custom']
    adapter._config_path.write_text(json.dumps(config))
    vendor['thinking_disabled'] = False
    assert sync()[pid] == config['providers'][pid]


def test_mixed_endpoints_and_disabled_models(direct, monkeypatch):
    vendor, key = direct
    vendor['endpoint_type'] = 'openai'
    key.update(skip_health_monitoring=False, disabled_models=['private'],
               models=[{'id': 'custom', 'reasoning_efforts': ['low']}, 'gpt-5.4', 'private'],
               model_metadata={}, endpoint_capabilities={
                   'custom': {'mode': 'manual', 'selected': ['anthropic_messages']},
                   'gpt-5.4': {'mode': 'manual', 'selected': ['openai_responses']}})
    blocks = OpenCodeAdapter()._build_provider_blocks(vendor, key, 'fixture')
    assert set(blocks) == {'fixture-anthropic', 'fixture-responses'}
    assert blocks['fixture-anthropic']['models']['custom']['capabilities']['reasoning']['effort'] == ['low']
    assert blocks['fixture-responses']['models']['gpt-5.4']['capabilities']['reasoning']['effort'][-1] == 'xhigh'
    pasted = json.loads('{' + copied_config(monkeypatch, vendor, key) + '}')
    assert len(pasted) == 2
    assert {b['package'].split('/')[-1]: list(b['models']) for b in pasted.values()} == {
        'anthropic-compatible': ['custom'], 'responses': ['gpt-5.4']}


@pytest.mark.parametrize('models', [[], ['gpt-5.4']])
def test_builtin_copy_is_still_a_complete_auth_document(direct, monkeypatch, models):
    vendor, key = direct
    vendor.update(name='openai', provider='openai', api_url='https://api.openai.com/v1', endpoint_type='openai')
    key['models'] = models
    auth = json.loads(copied_config(monkeypatch, vendor, key))
    assert list(auth.values()) == [{'type': 'api', 'key': 'synthetic'}]


def test_copy_distinguishes_custom_relay_from_renamed_zen(direct, monkeypatch):
    vendor, key = direct
    vendor.update(name='OpenCode relay', endpoint_type='openai')
    pasted = json.loads('{' + copied_config(monkeypatch, vendor, key) + '}')
    assert pasted['opencode-relay-k']['settings']['baseURL'] == vendor['api_url']
    vendor.update(name='My catalog', provider='zen', api_url='https://opencode.ai/zen/v1')
    assert json.loads(copied_config(monkeypatch, vendor, key)) == {
        'opencode-k': {'type': 'api', 'key': 'synthetic'}}


@pytest.mark.parametrize('protocol,npm', [('openai_chat', '@ai-sdk/openai-compatible'),
                                          ('openai_responses', '@ai-sdk/openai')])
def test_legacy_clipboard_is_a_v1_provider_entry(direct, monkeypatch, protocol, npm):
    vendor, key = direct
    vendor['endpoint_type'] = protocol
    key['model_metadata']['gpt-5.4'] = {'supported_reasoning_efforts': []}
    response = copy_response(monkeypatch, vendor, key, version='v1').get_json()
    pasted = json.loads('{"provider":{"existing":{},' + response['config_text'] + '}}')['provider']
    block = pasted['fixture-k']
    assert block == response['provider_block'] == response['provider_snippet']['fixture-k']
    assert set(block) == {'name', 'npm', 'options', 'models'} and block['npm'] == npm
    assert block['options'] == {'baseURL': vendor['api_url'], 'apiKey': 'synthetic', 'headers': vendor['headers']}
    models = block['models']
    assert models['private'] == {'name': 'gpt-6.3-astra', 'id': 'private'}
    assert models['gpt-4o'] == {'id': 'gpt-4o', 'name': 'gpt-4o', 'reasoning': False}
    assert models['gpt-6.3-astra']['name'] == 'custom'
    assert models['gpt-6.3-astra']['variants']['xhigh'] == {'reasoningEffort': 'xhigh'}
    assert all(v == {'disabled': True} for v in models['gpt-5.4']['variants'].values())
    # V1 merges user variants into the SDK defaults before hiding disabled entries.
    merged = dict.fromkeys(('low', 'medium', 'high'), {}) | models['custom']['variants']
    assert {k: v for k, v in merged.items() if not v.get('disabled')} == {
        'high': {'reasoningEffort': 'high'}, 'max': {'reasoningEffort': 'max'}}
    vendor['thinking_disabled'] = True
    block = json.loads('{' + copied_config(monkeypatch, vendor, key, version='v1') + '}')['fixture-k']
    assert all(m['reasoning'] is False and 'variants' not in m for m in block['models'].values())


@pytest.mark.parametrize('version', ['v1', 'v2'])
def test_copy_one_model_is_independent_of_sync_and_other_models(direct, monkeypatch, version):
    vendor, key = direct
    vendor['endpoint_type'] = 'openai'
    first, second = 'lab/a', 'lab-a'
    special = 'lab/中文?m=2+#&'
    key.update(models=[{'id': first, 'support_efforts': ['low']}, second, special, 'gpt-5.4'],
               skip_health_monitoring=False, sync_models=['gpt-5.4'], disabled_models=[first],
               default_model='gpt-5.4', model_aliases={first: 'Display only'},
               endpoint_capabilities={first: {'mode': 'manual', 'selected': ['anthropic_messages']},
                                      second: {'mode': 'manual', 'selected': ['openai_responses']},
                                      special: {'mode': 'manual', 'selected': ['gemini_generate']}},
               model_metadata={special: {'_inventory': {'reasoning_efforts': ['low', 'high']}}})
    before = deepcopy(direct)
    def copy(mid):
        return copied_config(monkeypatch, vendor, key, version=version, model_id=mid)
    snippets = [copy(mid) for mid in (first, second, special)]
    assert snippets[0] == copy(first)
    pasted = json.loads('{' + ','.join(snippets) + '}')
    assert len(pasted) == 3 and 'fixture-k' not in pasted
    a, b, c = pasted.values()
    for block, mid in zip((a, b, c), (first, second, special)):
        assert list(block['models']) == [mid]
        assert block['models'][mid]['id' if version == 'v1' else 'modelID'] == mid
        opts = block['options' if version == 'v1' else 'settings']
        assert opts == {'headers': vendor['headers'], 'apiKey': 'synthetic', 'baseURL': vendor['api_url']}
    model = a['models'][first]
    assert model['name'] == 'Display only'
    if version == 'v1':
        assert [x['npm'] for x in (a, b, c)] == ['@ai-sdk/anthropic', '@ai-sdk/openai', '@ai-sdk/google']
        assert model['variants']['low'] == {'thinking': {'type': 'adaptive'}, 'effort': 'low'}
        assert c['models'][special]['variants']['high'] == {'thinkingConfig': {'includeThoughts': True, 'thinkingLevel': 'high'}}
    else:
        assert [x['package'].split('/')[-1] for x in (a, b, c)] == ['anthropic-compatible', 'responses', 'google']
        assert model['capabilities']['reasoning']['effort'] == ['low']
    whole = json.loads('{' + copied_config(monkeypatch, vendor, key, version=version) + '}')
    assert list(whole['fixture-k']['models']) == ['gpt-5.4']
    assert direct == before


def test_single_copy_retains_fresh_detected_protocol(direct, monkeypatch):
    vendor, key = direct
    vendor['endpoint_type'] = 'openai'
    monkeypatch.setattr('core.endpoints.health_monitoring_enabled', lambda: True)
    verdict = {'healthy': True, 'checked_at': datetime.now(timezone.utc).isoformat()}
    key.update(skip_health_monitoring=False, models=['custom'], model_health={'custom': verdict},
               endpoint_capabilities={'custom': {'detected': ['anthropic_messages'],
                   'classified': ['openai_chat'], 'checked_at': verdict['checked_at'],
                   'checks': {'anthropic_messages': verdict}}})
    whole = json.loads('{' + copied_config(monkeypatch, vendor, key, version='v1') + '}')
    assert whole['fixture-k']['npm'] == '@ai-sdk/anthropic'
    key['sync_models'] = []
    single = copied_config(monkeypatch, vendor, key, version='v1', model_id='custom')
    assert list(json.loads('{' + single + '}').values()) == list(whole.values())


@pytest.mark.parametrize('version', ['v1', 'v2'])
def test_copy_mixed_key_empty_inventory_and_builtin_auth(direct, monkeypatch, version):
    vendor, key = direct
    vendor['endpoint_type'] = 'openai'
    key.update(models=['custom', 'gpt-5.4'], endpoint_capabilities={
        'custom': {'mode': 'manual', 'selected': ['anthropic_messages']},
        'gpt-5.4': {'mode': 'manual', 'selected': ['openai_responses']}})
    def entries():
        return json.loads('{' + copied_config(monkeypatch, vendor, key, version=version) + '}')
    assert {pid: list(b['models']) for pid, b in entries().items()} == {
        'fixture-k-anthropic': ['custom'], 'fixture-k-responses': ['gpt-5.4']}
    key['models'] = []
    empty = entries()['fixture-k']
    assert not empty['models'] and empty['options' if version == 'v1' else 'settings']['headers'] == vendor['headers']
    vendor.update(name='Renamed', provider='zen', api_url='https://opencode.ai/zen/v1')
    auth = copied_config(monkeypatch, vendor, key, version=version)
    key['models'] = ['custom']
    assert auth == copied_config(monkeypatch, vendor, key, version=version, model_id='custom')
    assert json.loads(auth) == {'opencode-k': {'type': 'api', 'key': 'synthetic'}}


@pytest.mark.parametrize('query,status', [({'version': 'v3'}, 400), ({'model_id': ''}, 400),
                                          ({'model_id': ['custom', 'private']}, 400),
                                          ({'model_id': 'missing'}, 404), ({'model_id': 'custom'}, 400)])
def test_invalid_copy_never_falls_back_to_credentials(direct, monkeypatch, query, status):
    vendor, key = direct
    key['endpoint_capabilities'] = {'custom': {'mode': 'manual', 'selected': []}}
    response = copy_response(monkeypatch, vendor, key, **query)
    assert response.status_code == status
    assert 'config_text' not in response.get_json() and b'synthetic' not in response.data


def test_kimi_toml_effort_list_and_disabled(direct):
    vendor, key = direct
    adapter = KimiCodeAdapter()
    data = {'models': {'mine': {'support_efforts': ['low']}}}
    adapter._upsert_provider_models(data, vendor, key)
    adapter._save(data)
    loaded = adapter._load()
    models = {m.get('model'): m for m in loaded['models'].values()}
    assert models['gpt-6.3-astra']['support_efforts'] == ['low', 'medium', 'high', 'xhigh', 'max']
    assert models['gpt-5.4']['support_efforts'] == ['low', 'medium', 'high', 'xhigh']
    assert models['gpt-5.4']['off_effort'] == 'none'
    assert models['kimi-k3']['support_efforts'] == ['low', 'high', 'max']
    assert 'support_efforts' not in models['gpt-4o']
    assert 'default_effort' not in models['gpt-6.3-astra']
    vendor.update(thinking_disabled=True, provider='kimi', endpoint_type='openai')
    adapter._upsert_provider_models(loaded, vendor, key)
    assert loaded['models'].pop('mine') == data['models']['mine']
    for m in loaded['models'].values():
        assert 'support_efforts' not in m and 'thinking' not in m.get('capabilities', [])

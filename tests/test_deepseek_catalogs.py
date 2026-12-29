"""Use temporary native profiles, including a second unowned provider."""
import pytest
import tomlkit
from ruamel.yaml import YAML

from backends.deepseek_harness import DeepSeekHarnessAdapter
from backends.deepseek_tui import DeepSeekTuiAdapter


@pytest.mark.parametrize('harness', [True, False])
def test_native_route_round_trip_and_removal(harness, tmp_path, monkeypatch):
    monkeypatch.setenv('DSH_HOME', str(tmp_path))
    monkeypatch.setenv('DSH_PROFILE', 'test')
    monkeypatch.setenv('CODEWHALE_CONFIG_PATH', str(tmp_path / 'client.toml'))
    adapter = DeepSeekHarnessAdapter() if harness else DeepSeekTuiAdapter()
    monkeypatch.setattr(adapter, '_writable', lambda: True)
    monkeypatch.setattr(adapter, 'should_sync', lambda *a: True)
    vendor = dict(id='v', name='fixture', provider='custom', endpoint_type='openai_chat',
                  api_url='https://example.invalid/v1', headers={'X-Template': 'test'})
    key = dict(id='k', name='local', api_key='fixture-only', models=['my-model'],
               model_aliases={'my-model': 'Display'}, skip_health_monitoring=True)
    route, = adapter._catalog_entries(vendor, key, adapter._pair_id(vendor, key))
    path = adapter._catalog_path
    path.parent.mkdir(parents=True, exist_ok=True)
    if harness:
        original = ('# fixture\n- id: llm-pi-ai\n  config:\n    providers:\n'
                    '      manual: {custom: true}\n')
        binding = f'      {route}: {{apiKeyEnv: LOCAL_REF, custom: true}}\n'
        def read():
            return YAML(typ='safe').load(path.read_text())[0]['config']['providers']
    else:
        original = '# fixture\n[providers.manual]\ncustom = true\n'
        binding = f'[providers.{route}]\napi_key_env = "LOCAL_REF"\ncustom = true\n'
        def read():
            return tomlkit.parse(path.read_text())['providers']
    path.write_text(original)
    adapter.on_key_added(vendor, key)
    assert path.read_text() == original
    path.write_text(original + binding)
    adapter.on_key_updated(vendor, key)
    cfg = read()[route]
    assert cfg['headers' if harness else 'http_headers'] == vendor['headers']
    if harness:
        assert cfg['models'] == [{'id': 'my-model', 'name': 'Display'}]
    else:
        assert cfg['model'] == 'my-model' and 'models' not in cfg
    assert cfg['custom'] and read()['manual']['custom']
    assert cfg['apiKeyEnv' if harness else 'api_key_env'] == 'LOCAL_REF'
    assert 'fixture-only' not in path.read_text() and '# fixture' in path.read_text()
    inode = path.stat().st_ino
    adapter.on_key_updated(vendor, key)
    assert path.stat().st_ino == inode
    adapter.on_key_removed(vendor, key)
    assert set(read()) == {'manual'}


def test_codewhale_preserves_eligible_default_and_unmanaged_names():
    adapter = DeepSeekTuiAdapter()
    name = 'ai-switch-' + 'a' * 24 + '-' + 'b' * 24
    user = {'model': 'own'}
    doc = {'providers': {'ai-switch-personal': user, name: {
        'model': 'second', 'api_key': '__KEYRING__', 'models': ['old']}}}
    target = {name: {'models': ['first', 'second'], 'api_key': 'dummy'}}
    adapter._merge_catalog(doc, target)
    assert doc['providers'][name] == {'model': 'second', 'api_key': '__KEYRING__'}
    target[name]['models'] = ['first']
    adapter._merge_catalog(doc, target)
    assert doc['providers'][name]['model'] == 'first'
    adapter._merge_catalog(doc, {})
    assert doc['providers'] == {'ai-switch-personal': user}

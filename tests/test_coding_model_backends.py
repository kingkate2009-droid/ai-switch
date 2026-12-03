import json

import pytest


@pytest.mark.parametrize('module,class_name,name,section', [
    ('pi_cli', 'PiCliAdapter', 'pi-cli', 'providers'),
    ('factory_droid', 'FactoryDroidAdapter', 'factory-droid', 'customModels'),
    ('kilo', 'KiloAdapter', 'kilo', 'provider'),
    ('crush', 'CrushAdapter', 'crush', 'providers'),
    ('oh_my_pi', 'OhMyPiAdapter', 'oh-my-pi', 'providers'),
])
def test_coding_model_adapter_discovers_preserves_and_reconciles(tmp_path, monkeypatch, module, class_name, name, section):
    import importlib
    from backends import init_backends, get_all
    from backends.base import BackendAdapter
    from core import data
    monkeypatch.setattr(BackendAdapter, 'is_installed', lambda self: True)
    monkeypatch.setattr(data, 'get_backend_config', lambda _name: {})
    monkeypatch.setattr(data, 'get_enabled_models', lambda _key: ['alpha', 'ignored'])
    monkeypatch.setattr(data, 'list_model_ids', lambda _key: ['alpha', 'ignored'])
    mod = importlib.import_module(f'backends.{module}')
    adapter_cls = getattr(mod, class_name)
    if name == 'pi-cli':
        monkeypatch.setenv('PI_CODING_AGENT_DIR', str(tmp_path / 'pi'))
    else:
        monkeypatch.setattr('pathlib.Path.home', lambda: tmp_path)
    monkeypatch.setattr(adapter_cls, 'models_for_sync', lambda self, _vendor, _key: ['alpha'])
    monkeypatch.setattr(adapter_cls, 'selected_model_endpoint', lambda self, _v, _k, _m: 'openai_chat')
    monkeypatch.setattr(adapter_cls, 'should_sync', lambda self, _v, _k: True)
    monkeypatch.setattr(adapter_cls, 'iter_syncable_keys', lambda self: [(vendor, key)])
    monkeypatch.setattr(adapter_cls, 'is_installed', lambda self: True)
    # Reset dynamic registry so discovery assertion is independent of test order.
    import backends
    monkeypatch.setattr(backends, '_adapters', {})
    init_backends()
    adapter = get_all()[name]
    vendor = {'id': 'vendor-1', 'name': 'Fixture', 'provider': 'openai', 'api_url': 'https://relay.example/v1'}
    key = {'id': 'key-1', 'name': 'Primary', 'api_key': 'fixture-secret', 'model_aliases': {'alpha': 'Alpha alias'}}
    path = adapter._catalog_path
    path.parent.mkdir(parents=True, exist_ok=True)
    original_user = {'id': 'user-owned'}
    initial = {section: [original_user] if section == 'customModels' else {'user': original_user},
               'otherSetting': {'keep': True}}
    if name == 'oh-my-pi':
        from ruamel.yaml import YAML
        YAML().dump(initial, path.open('w'))
        path.write_text('# keep this comment\n' + path.read_text())
    else:
        path.write_text(json.dumps(initial))
    adapter.reconcile()
    if name == 'oh-my-pi':
        from ruamel.yaml import YAML
        doc = YAML(typ='rt').load(path.read_text())
        assert '# keep this comment' in path.read_text()
    else:
        doc = json.loads(path.read_text())
    assert doc['otherSetting'] == {'keep': True}
    if section == 'providers':
        assert doc[section]['user'] == original_user
        managed = next(k for k in doc[section] if k.startswith('ai-switch-'))
        if name == 'crush':
            assert doc[section][managed]['type'] == 'completions'
            entry, = doc[section][managed]['models']
            assert entry == {'id': 'alpha', 'name': 'Alpha alias'}
            assert doc[section][managed]['api_key'] == 'fixture-secret'
        elif name == 'oh-my-pi':
            assert doc[section][managed]['apiKey'] == 'fixture-secret'
            assert doc[section][managed]['api'] == 'openai-completions'
            assert doc[section][managed]['baseUrl'] == 'https://relay.example/v1'
        else:
            entry, = doc[section][managed]['models']
            assert entry == {'id': 'alpha', 'name': 'Alpha alias', 'api': 'openai-completions'}
            assert doc[section][managed]['apiKey'] == 'fixture-secret'
    elif section == 'customModels':
        assert doc[section][0] == original_user
        managed = doc[section][1]
        assert managed['model'] == 'alpha' and managed['provider'] == 'generic-chat-completion-api'
        assert managed['apiKey'] == 'fixture-secret' and 'Alpha alias' in managed['displayName']
    elif name == 'kilo':
        managed = next(k for k in doc[section] if k.startswith('ai-switch-'))
        assert doc[section][managed]['npm'] == '@ai-sdk/openai-compatible'
        assert doc[section][managed]['models']['alpha']['name'] == 'Alpha alias'
        assert doc[section][managed]['options']['apiKey'] == 'fixture-secret'
    adapter.on_key_updated(vendor, key)
    adapter.on_key_removed(vendor, key)
    doc = YAML(typ='rt').load(path.read_text()) if name == 'oh-my-pi' else json.loads(path.read_text())
    assert doc['otherSetting'] == {'keep': True}
    if section == 'customModels':
        assert doc[section] == [original_user]
    else:
        assert doc[section] == {'user': original_user}


def test_pi_catalog_escapes_pi_config_value_syntax(tmp_path, monkeypatch):
    from backends.pi_cli import PiCliAdapter
    adapter = PiCliAdapter()
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(tmp_path))
    monkeypatch.setattr(adapter, 'models_for_sync', lambda _v, _k: ['alpha'])
    monkeypatch.setattr(adapter, 'selected_model_endpoint', lambda *_: 'openai_chat')
    entry = adapter._catalog_entries(
        {'id': 'vendor', 'name': 'V', 'provider': 'openai', 'api_url': 'https://relay.example/v1'},
        {'id': 'key', 'api_key': '!$literal'}, 'a' * 24,
    )
    provider = next(iter(entry.values()))
    assert provider['apiKey'] == '$!$$literal'


def test_factory_droid_does_not_store_variable_reference_as_api_key(tmp_path, monkeypatch):
    from backends.factory_droid import FactoryDroidAdapter
    adapter = FactoryDroidAdapter()
    monkeypatch.setattr('pathlib.Path.home', lambda: tmp_path)
    monkeypatch.setattr(adapter, 'models_for_sync', lambda _v, _k: ['alpha'])
    monkeypatch.setattr(adapter, 'selected_model_endpoint', lambda *_: 'openai_chat')
    entry = adapter._catalog_entries(
        {'id': 'vendor', 'name': 'V', 'provider': 'openai', 'api_url': 'https://relay.example/v1'},
        {'id': 'key', 'api_key': '${INHERITED_SECRET}'}, 'a' * 24,
    )
    assert entry == {}


@pytest.mark.parametrize('module,class_name,package', [
    ('kilo', 'KiloAdapter', {'openai_chat': '@ai-sdk/openai-compatible',
                             'openai_responses': '@ai-sdk/openai',
                             'anthropic_messages': '@ai-sdk/anthropic'}),
    ('crush', 'CrushAdapter', {'openai_chat': 'completions',
                               'openai_responses': 'responses',
                               'anthropic_messages': 'messages'}),
])
@pytest.mark.parametrize('endpoint,base_url', [
    ('openai_chat', 'https://relay.example/v1'),
    ('openai_responses', 'https://relay.example/v1'),
    ('anthropic_messages', 'https://relay.example/anthropic'),
])
def test_kilo_and_crush_map_each_supported_wire(module, class_name, package, endpoint, base_url):
    import importlib
    adapter = getattr(importlib.import_module(f'backends.{module}'), class_name)()
    vendor = {'id': 'v', 'name': 'V', 'provider': 'openai', 'api_url': base_url}
    key = {'id': 'k', 'api_key': 'fixture-secret', 'model_aliases': {'alpha': 'Alpha'}}
    adapter.models_for_sync = lambda _v, _k: ['alpha']
    adapter.selected_model_endpoint = lambda *_: endpoint
    doc = adapter._catalog_entries(vendor, key, 'a' * 24)
    entry, = doc.values()
    if module == 'kilo':
        assert entry['npm'] == package[endpoint]
        assert entry['options']['baseURL'] == base_url
        assert entry['models']['alpha']['name'] == 'Alpha'
    else:
        assert entry['type'] == package[endpoint]
        assert entry['base_url'] == base_url
        assert entry['models'] == [{'id': 'alpha', 'name': 'Alpha'}]


def test_invalid_and_symlinked_catalogs_are_never_overwritten(tmp_path, monkeypatch):
    from backends.pi_cli import PiCliAdapter
    adapter = PiCliAdapter()
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(tmp_path / 'pi'))
    path = adapter._catalog_path
    path.parent.mkdir(parents=True)
    path.write_text('{broken')
    with pytest.raises(ValueError):
        adapter._edit_catalog({'ai-switch-' + 'a' * 24: {'models': []}})
    assert path.read_text() == '{broken'
    target = tmp_path / 'target.json'
    target.write_text('{}')
    path.unlink()
    path.symlink_to(target)
    with pytest.raises(ValueError):
        adapter._edit_catalog({})
    assert target.read_text() == '{}'


@pytest.mark.parametrize('endpoint,expected_base,pi_api,droid_provider', [
    ('openai_chat', 'https://relay.example/v1', 'openai-completions', 'generic-chat-completion-api'),
    ('openai_responses', 'https://relay.example/v1', 'openai-responses', 'openai'),
    ('anthropic_messages', 'https://relay.example/anthropic', 'anthropic-messages', 'anthropic'),
])
def test_supported_wire_formats_are_native_and_base_urls_match_sdk_contracts(
        endpoint, expected_base, pi_api, droid_provider, monkeypatch, tmp_path):
    from backends.factory_droid import FactoryDroidAdapter
    from backends.pi_cli import PiCliAdapter
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(tmp_path / 'pi'))
    monkeypatch.setattr('pathlib.Path.home', lambda: tmp_path)
    vendor = {'id': 'vendor', 'name': 'V', 'provider': 'openai',
              'api_url': 'https://relay.example/v1/chat/completions' if endpoint != 'anthropic_messages'
                         else 'https://relay.example/anthropic'}
    key = {'id': 'key', 'api_key': 'fixture-secret'}
    for adapter in (PiCliAdapter(), FactoryDroidAdapter()):
        monkeypatch.setattr(adapter, 'models_for_sync', lambda _v, _k: ['alpha'])
        monkeypatch.setattr(adapter, 'selected_model_endpoint', lambda _v, _k, _m: endpoint)
        entries = adapter._catalog_entries(vendor, key, 'a' * 24)
        entry = next(iter(entries.values()))
        assert entry['baseUrl' if adapter.name == 'factory-droid' else 'baseUrl'] == expected_base
        if adapter.name == 'pi-cli':
            assert entry['models'][0]['api'] == pi_api
        else:
            assert entry['provider'] == droid_provider


@pytest.mark.parametrize('module,class_name', [('pi_cli', 'PiCliAdapter'),
                                                ('factory_droid', 'FactoryDroidAdapter')])
def test_azure_api_key_header_is_not_serialized_as_bearer(monkeypatch, module, class_name):
    import importlib
    from core.providers import PROVIDER_MAP
    adapter = getattr(importlib.import_module(f'backends.{module}'), class_name)()
    monkeypatch.setattr(adapter, 'models_for_sync', lambda _v, _k: ['alpha'])
    monkeypatch.setattr(adapter, 'selected_model_endpoint', lambda *_: 'openai_chat')
    vendor = {'id': 'v', 'name': 'Xiaomi', 'provider': 'xiaomi-token-plan',
              'api_url': 'https://relay.example/v1'}
    key = {'id': 'k', 'api_key': 'fixture-secret'}
    assert adapter._catalog_entries(vendor, key, 'a' * 24) == {}

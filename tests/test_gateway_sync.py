import copy
import json
import stat

import pytest

import app as module
import backends
from core import data, gateway as gw, gateway_sync as sync
from test_gateway import inventory, group


def settings(row, **extra):
    return dict(mode='gateway', base_url='http://127.0.0.1:8787', group_ids=[row['id']],
                default_group_id=row['id'], **extra)


def test_single_model_without_group_public_call_and_revocation(inventory, tmp_path, monkeypatch):
    from test_gateway import Upstream
    owner = inventory[0]
    owner['api_key'] = 'downstream-secret'
    adapter = adapter_for('aider', monkeypatch, tmp_path)
    monkeypatch.setattr(backends, '_adapters', {'aider': adapter})
    monkeypatch.setattr(module, 'get_backend', lambda name: adapter)
    client = module.app.test_client()
    endpoint = '/api/backends/aider/gateway-sync'
    assert client.get(endpoint + '?model_owner=d&q=et').json == {'models':['beta']}
    assert client.get(endpoint + '?model_owner=other').json == {'models':[]}
    catalog = client.get(endpoint).json
    assert catalog['model_owners'] == [{'id':'d','name':'Downstream'}] and catalog['model_protocols'] == ['openai_chat']
    target = dict(mode='gateway', base_url='http://127.0.0.1:8787', model_target={'model':'beta','downstream_id':'d','protocol':'openai_chat'})
    preview = client.post(endpoint, json=target)
    assert preview.json['valid'] and not list(tmp_path.iterdir())
    assert not any(s in preview.text + json.dumps(catalog) for s in ('private-','downstream-secret'))
    put_url = '/api/backends/aider/sync-config'
    assert client.put(put_url, json={'gateway_sync':target}).status_code == 200
    assert gw.groups() == [] and data.get_backend_config('aider')['gateway_sync'] == target
    cfg = sync._load_document(adapter._config_path)
    assert cfg['model'] == 'openai/beta'
    headers = {'Authorization':'Bearer ' + cfg['openai-api-key']}
    body = {'model':cfg['model'].split('/',1)[1], 'messages':[{'role':'user','content':'hello'}]}
    calls = []
    monkeypatch.setattr(module, '_gateway_send', lambda m, b, *a, **kw: calls.append((m['key']['api_key'], b['model'])) or Upstream())
    monkeypatch.setattr(module, '_gateway_usage', lambda *a: None)
    assert client.post('/v1/chat/completions',json=body,headers=headers).status_code == 200
    owner['routes'] = []
    assert client.put(put_url,json={'gateway_sync':target}).status_code == 400
    assert not client.post(endpoint,json=target).json['valid']
    denied = client.post('/v1/chat/completions',json=body,headers=headers)
    assert denied.status_code == 404 and 'No eligible route' in denied.text
    assert calls == [('private-1','beta')]


def test_single_model_requires_exact_native_authorized_target(inventory, monkeypatch):
    model = dict(model='alpha', protocol='openai_responses', downstream_id='d')
    raw = dict(mode='gateway',model_target=model)
    monkeypatch.setattr(gw,'effective_model_endpoints',lambda *a: ['openai_chat'])
    with pytest.raises(ValueError): sync.plan('codex-cli', raw)
    with pytest.raises(ValueError): sync.plan('aider', raw)
    model['protocol'] = 'openai_chat'
    assert sync.plan('aider', raw)['groups'][0]['client_model'] == 'alpha'
    with pytest.raises(ValueError): sync.plan('aider', dict(raw, group_ids=['g']))
    model['model'] = 'provider/alpha'
    with pytest.raises(ValueError): sync.plan('aider', raw)
    row = group()
    model['model'] = row['name']
    with pytest.raises(ValueError): sync.plan('aider', raw)


@pytest.fixture
def goose_target(inventory, tmp_path, monkeypatch):
    from backends.goose import GooseAdapter
    monkeypatch.setenv('GOOSE_PATH_ROOT', str(tmp_path))
    for k in ('GOOSE_PROVIDER', 'GOOSE_MODEL', sync.GOOSE_SECRET):
        monkeypatch.delenv(k, raising=False)
    adapter = GooseAdapter()
    assert adapter._config_dir == tmp_path / 'config'
    config = {'GOOSE_DISABLE_KEYRING': True, 'active_provider': 'other', 'providers': {
        'other': {'enabled': True, 'model': 'old'}}, 'extensions': {'example': {'enabled': False}}}
    secrets = {'OPENAI_API_KEY': 'user-fixture'}
    adapter._save_config(config)
    adapter._save_secrets(secrets)
    inventory[0]['api_key'] = 'downstream-secret'
    row = group(client_model='team/chat')
    return adapter, sync.plan('goose', settings(row)), config, secrets


def test_goose_file_secret_rotation_and_restore(goose_target, inventory, monkeypatch):
    adapter, target, config, secrets = goose_target
    assert 'downstream-secret' not in json.dumps(target)
    monkeypatch.setattr(adapter, 'is_installed', lambda: True)
    data.save_backend_config('goose', {'gateway_sync': target})
    adapter.reconcile()
    (provider_file, _, _), *_ = sync._documents(adapter)
    provider = json.loads(provider_file.read_text())
    active = adapter._load_config()
    assert active['active_provider'] == provider['name'] == provider_file.stem
    assert active['providers'][provider['name']]['model'] == provider['models'][0]['name'] == 'team/chat'
    assert provider['engine'] == 'openai' and provider['dynamic_models'] is False
    assert provider['base_url'] + '/' + provider['base_path'] == 'http://127.0.0.1:8787/v1/chat/completions'
    assert 'downstream-secret' not in provider_file.read_text() + adapter._config_path.read_text()
    def backups():
        return set(adapter._config_dir.rglob('*.bak'))
    prior = backups()
    sync.apply(adapter, target)
    assert backups() == prior
    inventory[0]['api_key'] = 'rotated-secret'
    sync.apply(adapter, target)
    assert adapter._load_secrets() == {**secrets, provider['api_key_env']: 'rotated-secret'}
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in [*backups(), provider_file, adapter._secrets_path, adapter._config_path])
    active['extensions']['example']['enabled'] = True
    adapter._save_config(active)
    data.save_backend_config('goose', {'gateway_sync': {'mode': 'direct'}})
    monkeypatch.setattr(adapter, 'is_installed', lambda: True)
    adapter.reconcile()
    assert not provider_file.exists() and adapter._load_secrets() == secrets
    assert adapter._load_config() == dict(config, extensions=active['extensions'])


@pytest.mark.parametrize('conflict', ['keyring', 'env', 'provider', 'credential', 'edited', 'path-root'])
def test_goose_refuses_ambiguous_writes(goose_target, monkeypatch, tmp_path, conflict):
    adapter, target, config, secrets = goose_target
    root = adapter._config_dir
    provider = sync._documents(adapter)[0][0]
    if conflict == 'keyring':
        adapter._save_config(dict(config, GOOSE_DISABLE_KEYRING=False))
        monkeypatch.setenv('GOOSE_DISABLE_KEYRING','1')  # service env alone is insufficient
    elif conflict == 'env':
        monkeypatch.setenv(sync.GOOSE_SECRET,'override')
    elif conflict == 'provider':
        sync._write_json(provider, {'user': True})
    elif conflict == 'credential':
        adapter._save_secrets(dict(secrets, **{sync.GOOSE_SECRET:'in-use'}))
    else:
        sync.apply(adapter, target)
        if conflict == 'edited':
            sync._write_json(provider, dict(json.loads(provider.read_text()), base_url='https://other.invalid'))
        else:
            monkeypatch.setenv('GOOSE_PATH_ROOT', str(tmp_path / 'other'))
    def snapshot():
        return {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    before = snapshot()
    with pytest.raises(ValueError, match='Goose'):
        sync.apply(adapter, target)
    assert snapshot() == before


def test_goose_recovers_partial_write(goose_target, monkeypatch):
    adapter, target, config, secrets = goose_target
    write = sync._write_text
    def interrupted(path, text):
        if path == adapter._config_path:
            raise OSError('disk full')
        write(path, text)
    with monkeypatch.context() as m:
        m.setattr(sync, '_write_text', interrupted)
        with pytest.raises(OSError):
            sync.apply(adapter, target)
    assert adapter._load_config() == config and sync.GOOSE_SECRET in adapter._load_secrets()
    sync.apply(adapter, {'mode':'direct'})
    assert adapter._load_config() == config and adapter._load_secrets() == secrets
    assert not sync._documents(adapter)[0][0].exists()


def test_cline_v1_store_lifecycle(inventory, tmp_path, monkeypatch):
    from backends.cline import ClineAdapter
    path = tmp_path / 'providers.json'
    monkeypatch.setattr(ClineAdapter, '_providers_path', property(lambda self: path))
    adapter = ClineAdapter()
    inventory[0]['api_key'] = 'downstream-secret'
    row = group(client_model='team/chat')
    target = sync.plan('cline', settings(row))
    assert 'downstream-secret' not in json.dumps(target)
    previous = {'settings': {'provider': 'other', 'apiKey': 'fixture-user-key'},
                'tokenSource': 'manual', 'updatedAt': '2026-11-01T00:00:00Z'}
    initial = {'version': 1, 'providers': {'other': previous}, 'lastUsedProvider': 'other'}
    for bad in (None, {'version': 2, 'providers': {}}, dict(initial, providers={sync.PREFIX: previous})):
        if bad is not None:
            path.write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            sync.apply(adapter, target)
        assert (json.loads(path.read_text()) if path.exists() else None) == bad
        assert not list(tmp_path.glob('*.bak'))
    path.write_text(json.dumps(initial))
    monkeypatch.setattr(adapter, 'is_installed', lambda: True)
    data.save_backend_config('cline', {'gateway_sync': settings(row)})
    adapter.reconcile()
    doc = json.loads(path.read_text())
    assert doc['lastUsedProvider'] == sync.PREFIX
    assert doc['providers'][sync.PREFIX]['settings'] == {
        'provider': sync.PREFIX, 'model': 'team/chat', 'protocol': 'openai-chat',
        'client': 'openai-compatible', 'baseUrl': 'http://127.0.0.1:8787/v1', 'apiKey': 'downstream-secret'}
    assert doc['providers']['other'] == previous
    sync.apply(adapter, target)
    backup, = tmp_path.glob('*.bak')
    assert json.loads(backup.read_text()) == initial
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (path, backup))
    doc['providers'][sync.PREFIX]['settings']['model'] = 'manual-edit'
    path.write_text(json.dumps(doc))
    direct = {'mode': 'direct'}
    with pytest.raises(ValueError, match='manually changed'):
        sync.apply(adapter, direct)
    assert json.loads(path.read_text()) == doc
    doc['providers'][sync.PREFIX]['settings']['model'] = 'team/chat'
    doc['providers']['other']['settings']['model'] = 'new-selection'
    path.write_text(json.dumps(doc))
    sync.apply(adapter, direct)
    assert json.loads(path.read_text()) == dict(initial, providers={'other': doc['providers']['other']})
    responses = gw.save_group(dict(row, protocol='openai_responses'), row['id'])
    with pytest.raises(ValueError, match='incompatible'):
        sync.plan('cline', settings(responses))


def adapter_for(name, monkeypatch, tmp_path):
    from backends.opencode import OpenCodeAdapter
    from backends.codex_cli import CodexCliAdapter
    from backends.claude_code import ClaudeCodeAdapter
    from backends.openclaw import OpenClawAdapter
    from backends.base import BackendAdapter
    from backends.aider import AiderAdapter
    from backends.qwencode import QwenCodeAdapter
    from backends.kimi_code import KimiCodeAdapter
    from backends.continue_dev import ContinueAdapter
    from backends.hermes import HermesAdapter
    from backends.grok_cli import GrokCliAdapter
    from backends.copilot_cli import CopilotCliAdapter
    from backends.workbuddy import WorkBuddyAdapter
    import backends.openclaw as oc
    monkeypatch.setattr(BackendAdapter, 'is_installed', lambda self: True)
    if name == 'openclaw':
        monkeypatch.setattr(oc, 'OPENCLAW_CONFIG_DIR', tmp_path)
        monkeypatch.setattr(oc, 'OPENCLAW_CONFIG_PATH', tmp_path / 'openclaw.json')
        monkeypatch.setattr(oc, 'AGENT_DIR', tmp_path)
        monkeypatch.setattr(oc, 'AGENT_AUTH_PATH', tmp_path / 'auth-profiles.json')
        monkeypatch.setattr(oc, 'AGENT_MODELS_PATH', tmp_path / 'models.json')
        return OpenClawAdapter()
    if name == 'opencode':
        monkeypatch.setattr(OpenCodeAdapter, '_config_dir', property(lambda self: tmp_path))
        return OpenCodeAdapter()
    if name == 'claude-code':
        monkeypatch.setattr(ClaudeCodeAdapter, '_settings_path', property(lambda self: tmp_path / 'settings.json'))
        return ClaudeCodeAdapter()
    if name in ('aider', 'qwencode', 'kimi-code'):
        cls = {'aider': AiderAdapter, 'qwencode': QwenCodeAdapter, 'kimi-code': KimiCodeAdapter}[name]
        field = '_settings_path' if name == 'qwencode' else '_config_path'
        filename = {'aider': 'aider.yml', 'qwencode': 'settings.json', 'kimi-code': 'config.toml'}[name]
        monkeypatch.setattr(cls, field, property(lambda self: tmp_path / filename))
        return cls()
    if name == 'continue':
        monkeypatch.setattr(ContinueAdapter, '_config_yaml_path', property(lambda self: tmp_path / 'config.yaml'))
        return ContinueAdapter()
    if name == 'hermes':
        monkeypatch.setattr(HermesAdapter, '_config_path', property(lambda self: tmp_path / 'config.yaml'))
        monkeypatch.setattr(HermesAdapter, '_env_path', property(lambda self: tmp_path / '.env'))
        return HermesAdapter()
    if name == 'grok-cli':
        monkeypatch.setattr(GrokCliAdapter, '_grok_config_path', property(lambda self: tmp_path / 'config.toml'))
        return GrokCliAdapter()
    if name == 'copilot-cli':
        monkeypatch.setattr(CopilotCliAdapter, '_settings_path', property(lambda self: tmp_path / 'settings.json'))
        monkeypatch.setattr(CopilotCliAdapter, '_providers_path', property(lambda self: tmp_path / 'providers.json'))
        return CopilotCliAdapter()
    if name == 'workbuddy':
        monkeypatch.setattr(WorkBuddyAdapter, '_models_path', property(lambda self: tmp_path / 'models.json'))
        return WorkBuddyAdapter()
    adapter = CodexCliAdapter()
    adapter._codex_dir = tmp_path
    adapter._auth_path = tmp_path / 'auth.json'
    adapter._config_path = tmp_path / 'config.toml'
    return adapter


@pytest.mark.parametrize('name,protocol', [
    ('openclaw', 'openai_chat'), ('openclaw', 'openai_responses'), ('openclaw', 'anthropic_messages'), ('openclaw', 'gemini_generate'),
    ('opencode', 'openai_chat'), ('opencode', 'openai_responses'),
    ('opencode', 'anthropic_messages'), ('opencode', 'gemini_generate'),
    ('codex-cli', 'openai_responses'), ('claude-code', 'anthropic_messages'),
    ('aider', 'openai_chat'),
    ('continue', 'openai_chat'), ('continue', 'anthropic_messages'),
    ('hermes', 'openai_chat'), ('hermes', 'openai_responses'), ('hermes', 'anthropic_messages'),
    ('grok-cli', 'openai_chat'), ('grok-cli', 'openai_responses'), ('grok-cli', 'anthropic_messages'),
    ('copilot-cli', 'openai_chat'), ('copilot-cli', 'openai_responses'), ('copilot-cli', 'anthropic_messages'),
    ('workbuddy', 'openai_chat'), ('workbuddy', 'openai_responses'),
    *[(name, protocol) for name in ('qwencode', 'kimi-code') for protocol in gw.PROTOCOLS],
])
def test_native_files_backup_idempotence_and_restore(inventory, monkeypatch, tmp_path, name, protocol):
    inventory[0]['api_key'] = 'downstream-secret'
    for key in inventory[2].values():
        key['model_metadata'] = {model: {'context_window': 32768} for model in key['models']}
    row = group()
    row = gw.save_group(dict(row, protocol=protocol), row['id'])
    adapter = adapter_for(name, monkeypatch, tmp_path)
    documents = sync._documents(adapter)
    initial = []
    for path, _, save in documents:
        original = {'user_setting': 'keep'}
        save(copy.deepcopy(original))
        initial.append(original)
    target = sync.plan(name, settings(row))
    assert 'secret' not in json.dumps(target)
    data.save_backend_config(name, {'gateway_sync': settings(row), 'sync_vendors': ['unchanged']})
    adapter.reconcile()
    rendered = [sync._load_document(path, load) for path, load, _ in documents]
    pid = sync.PREFIX + '-' + row['id']
    model = row['name']
    if name == 'opencode':
        entry = rendered[0]['providers'][pid]
        assert entry['models'][model]['modelID'] == model
        assert entry['settings']['apiKey'] == 'downstream-secret'
        assert entry['settings']['baseURL'] == target['groups'][0]['base_url']
        assert entry['package'].startswith('@opencode/ai/providers/')
    elif name == 'codex-cli':
        assert rendered[0]['model_providers'][pid]['wire_api'] == 'responses'
        assert rendered[0]['model'] == model and rendered[0]['model_provider'] == pid
        assert rendered[1]['OPENAI_API_KEY'] == 'downstream-secret'
    elif name == 'claude-code':
        assert rendered[0]['env']['ANTHROPIC_BASE_URL'] == 'http://127.0.0.1:8787'
        assert rendered[0]['env']['ANTHROPIC_MODEL'] == model
        assert rendered[0]['env']['ANTHROPIC_DEFAULT_HAIKU_MODEL'] == model
    elif name == 'aider':
        assert rendered[0]['openai-api-key'] == 'downstream-secret'
        assert rendered[0]['openai-api-base'] == 'http://127.0.0.1:8787/v1'
        assert all(rendered[0][f] == 'openai/' + model for f in ('model', 'weak-model', 'editor-model'))
    elif name == 'qwencode':
        cfg = rendered[0]
        entry = cfg['modelProviders'][sync.PREFIX][0]
        assert entry['id'] == model and cfg['model']['name'] == model
        assert cfg['env'][entry['envKey']] == 'downstream-secret'
        assert cfg['security']['auth']['selectedType'] == sync.PREFIX
        assert cfg['providerProtocol'][sync.PREFIX] == {
            'openai_chat': 'openai', 'openai_responses': 'openai',
            'anthropic_messages': 'anthropic', 'gemini_generate': 'gemini'}[protocol]
        assert entry['baseUrl'] == ('http://127.0.0.1:8787/v1' if protocol.startswith('openai') else 'http://127.0.0.1:8787')
        if protocol.startswith('openai'):
            assert entry['wireApi'] == ('responses' if protocol == 'openai_responses' else 'chat-completions')
    elif name == 'kimi-code':
        cfg = rendered[0]
        assert cfg['default_model'] == pid
        assert cfg['models'][pid]['model'] == model
        assert cfg['models'][pid]['max_context_size'] == 32768
        assert cfg['providers'][pid]['api_key'] == 'downstream-secret'
        assert cfg['providers'][pid]['type'] == {
            'openai_chat': 'openai_legacy', 'openai_responses': 'openai_responses',
            'anthropic_messages': 'anthropic', 'gemini_generate': 'gemini'}[protocol]
        assert cfg['providers'][pid]['base_url'] == ('http://127.0.0.1:8787/v1' if protocol.startswith('openai') else 'http://127.0.0.1:8787')
    elif name == 'continue':
        entry = next(m for m in rendered[0]['models'] if m['name'].startswith('AI Switch Gateway'))
        assert entry['model'] == model
        assert entry['provider'] == ('anthropic' if protocol == 'anthropic_messages' else 'openai')
        assert entry['apiBase'] == 'http://127.0.0.1:8787/v1'
        assert entry['requestOptions']['headers'] == (
            {'x-api-key': 'downstream-secret', 'anthropic-version': '2023-06-01'}
            if protocol == 'anthropic_messages' else {'Authorization': 'Bearer downstream-secret'})
    elif name == 'hermes':
        model_cfg = rendered[0]['model']
        assert model_cfg['default'] == model
        assert model_cfg['provider'] == 'custom'
        assert model_cfg['base_url'] == target['groups'][0]['base_url']
        assert model_cfg['api_mode'] == {
            'openai_chat': 'chat_completions', 'openai_responses': 'codex_responses',
            'anthropic_messages': 'anthropic_messages'}[protocol]
        assert model_cfg['key_env'] == 'AI_SWITCH_GATEWAY_KEY'
        assert rendered[1]['AI_SWITCH_GATEWAY_KEY'] == 'downstream-secret'
    elif name == 'grok-cli':
        entry = rendered[0]['model'][pid]
        assert entry['model'] == model
        assert entry['base_url'] == 'http://127.0.0.1:8787/v1'
        assert entry['api_key'] == 'downstream-secret'
        assert entry['api_backend'] == {
            'openai_chat': 'chat_completions',
            'openai_responses': 'responses',
            'anthropic_messages': 'messages',
        }[protocol]
        assert rendered[0]['models']['default'] == pid
    elif name == 'copilot-cli':
        settings_doc, providers_doc = rendered
        provider = providers_doc['providers'][0]
        model_entry = providers_doc['models'][0]
        assert settings_doc['model'] == pid + '/' + model
        assert provider['name'] == pid
        assert provider['type'] == ('anthropic' if protocol == 'anthropic_messages' else 'openai')
        assert provider['baseUrl'] == target['groups'][0]['base_url']
        assert provider['apiKey'] == 'downstream-secret'
        if protocol == 'openai_responses':
            assert provider['wireApi'] == 'responses'
        else:
            assert 'wireApi' not in provider
        assert model_entry == {'id': model, 'provider': pid}
    elif name == 'workbuddy':
        cfg = rendered[0]
        entry = next(m for m in cfg['models'] if m.get('vendor') == sync.WORKBUDDY_MANAGED_VENDOR)
        assert entry['id'] == model
        assert entry['apiKey'] == 'downstream-secret'
        assert entry['supportsToolCall'] is True
        if protocol == 'openai_chat':
            assert entry['url'] == 'http://127.0.0.1:8787/v1/chat/completions'
            assert 'api' not in entry
        else:
            assert entry['url'] == 'http://127.0.0.1:8787/v1'
            assert entry['api'] == 'openai-responses'
        assert cfg['availableModels'] == [model]
    else:
        assert rendered[0]['models']['providers'][pid]['models'][0]['id'] == model
        assert rendered[1]['profiles'][pid]['key'] == 'downstream-secret'
        assert rendered[2]['providers'][pid] == rendered[0]['models']['providers'][pid]
        if protocol == 'openai_responses':
            assert rendered[2]['providers'][pid]['api'] == 'openai-responses'
    assert all(doc['user_setting'] == 'keep' for doc in rendered)
    assert all('private-' not in json.dumps(doc) for doc in rendered)
    # Use the generated target through the public gateway to verify model names
    # and downstream credentials resolve to authorized real upstream IDs.
    from test_gateway import Upstream
    sent = []
    native = {
        'openai_chat': {'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]},
        'openai_responses': {'output': [{'type': 'message', 'role': 'assistant',
            'content': [{'type': 'output_text', 'text': 'ok'}]}]},
        'anthropic_messages': {'content': [{'type': 'text', 'text': 'ok'}]},
        'gemini_generate': {'candidates': [{'content': {'role': 'model', 'parts': [{'text': 'ok'}]}}]},
    }
    monkeypatch.setattr(module, '_gateway_send', lambda member, body, *a, **kw:
                        sent.append((member, body)) or Upstream(chunks=[json.dumps(native[protocol]).encode()]))
    monkeypatch.setattr(module, '_gateway_usage', lambda *a: None)
    client = module.app.test_client()
    if protocol == 'gemini_generate':
        response = client.post('/v1beta/models/' + model + ':generateContent',
            json={'contents': [{'role': 'user', 'parts': [{'text': 'hello'}]}]},
            headers={'x-goog-api-key': 'downstream-secret'})
    else:
        path = {'openai_chat': '/v1/chat/completions', 'openai_responses': '/v1/responses',
                'anthropic_messages': '/v1/messages'}[protocol]
        body = {'model': model, 'max_tokens': 10, 'messages': [{'role': 'user', 'content': 'hello'}]}
        if protocol == 'openai_responses':
            body = {'model': model, 'input': 'hello'}
        response = client.post(path, json=body, headers={'Authorization': 'Bearer downstream-secret'})
    assert response.status_code == 200, response.get_json()
    assert sent[0][0]['key']['api_key'] == 'private-1' and sent[0][1]['model'] == 'alpha'
    backups = list(tmp_path.glob('*.bak'))
    assert len(backups) == len(documents)
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in backups)
    adapter.reconcile()
    assert len(list(tmp_path.glob('*.bak'))) == len(backups)
    # A member change behind a stable group name requires no tool configuration change.
    gw.save_group(dict(row, members=[row['members'][1]]), row['id'])
    adapter.reconcile()
    assert len(list(tmp_path.glob('*.bak'))) == len(backups)
    if name == 'workbuddy':
        edited = sync._load_document(documents[0][0], documents[0][1])
        edited['models'].append({'id': 'manual/after-sync', 'name': 'Added manually',
                                 'vendor': 'User', 'apiKey': 'user-secret',
                                 'url': 'https://direct.invalid/v1/chat/completions'})
        edited['availableModels'].append('manual/after-sync')
        documents[0][2](edited)
    sync.apply(adapter, {'mode': 'direct'})
    restored = [sync._load_document(path, load) for path, load, _ in documents]
    for doc in restored:
        assert doc['user_setting'] == 'keep'
        assert 'downstream-secret' not in json.dumps(doc)
        assert pid not in json.dumps(doc)
    if name == 'workbuddy':
        assert [m['id'] for m in restored[0]['models']] == ['manual/after-sync']
        assert restored[0]['availableModels'] == ['manual/after-sync']
    assert not data.load_kv_payload('gateway_tool_sync_' + name, {})


@pytest.mark.parametrize('change', ['disable_group', 'disable_owner', 'revoke', 'protocol', 'not_installed', 'disabled'])
@pytest.mark.parametrize('name', ['opencode', 'aider', 'qwencode', 'kimi-code'])
def test_invalid_or_uninstalled_never_writes_even_forced(inventory, monkeypatch, tmp_path, change, name):
    owner = inventory[0]
    owner['api_key'] = 'downstream-secret'
    row = group()
    for key in inventory[2].values():
        key['model_metadata'] = {model: {'context_window': 32768} for model in key['models']}
    adapter = adapter_for(name, monkeypatch, tmp_path)
    config = {'gateway_sync': settings(row)}
    data.save_backend_config(adapter.name, config)
    if change == 'disable_group':
        gw.save_group(dict(row, enabled=False), row['id'])
    elif change == 'disable_owner':
        owner['enabled'] = False
    elif change == 'revoke':
        owner['routes'] = []
    elif change == 'protocol':
        owner['endpoint_types'] = []
    elif change == 'not_installed':
        monkeypatch.setattr(adapter, 'is_installed', lambda: False)
    else:
        data.save_backend_config(adapter.name, dict(config, disabled=True))
    monkeypatch.setattr(backends, '_adapters', {adapter.name: adapter})
    result = backends.reconcile_all(key_ids=['v:1'], force=True)
    assert result[adapter.name]['skipped'] and not list(tmp_path.iterdir())
    assert backends.preview_push_all()['will_write'] == 0


def test_rotation_multiple_groups_restore_preserves_user_edits(inventory, monkeypatch, tmp_path):
    owner = inventory[0]
    owner['api_key'] = 'downstream-secret'
    first = group()
    second = gw.save_group(dict(first, name='other-group', id='', protocol='anthropic_messages'))
    adapter = adapter_for('opencode', monkeypatch, tmp_path)
    raw = settings(first)
    raw['group_ids'].append(second['id'])
    sync.apply(adapter, sync.plan('opencode', raw))
    owner['api_key'] = 'rotated-secret'
    raw['group_ids'] = [second['id']]
    raw['default_group_id'] = second['id']
    sync.apply(adapter, sync.plan('opencode', raw))
    cfg = sync._load_document(adapter._config_path, None)
    assert sync.PREFIX + '-' + first['id'] not in cfg['providers']
    assert 'downstream-secret' not in json.dumps(cfg)
    cfg['model'] = 'manual/custom'
    cfg['custom_setting'] = 'keep'
    sync._write_json(adapter._config_path, cfg)
    sync.apply(adapter, {'mode': 'direct'})
    cfg = sync._load_document(adapter._config_path, None)
    assert cfg['model'] == 'manual/custom' and cfg['custom_setting'] == 'keep'
    assert not cfg['providers']


def test_workbuddy_restore_preserves_user_model_with_same_id(inventory, monkeypatch, tmp_path):
    inventory[0]['api_key'] = 'downstream-secret'
    row = group()
    adapter = adapter_for('workbuddy', monkeypatch, tmp_path)
    document = sync._documents(adapter)[0]
    user_model = {'id': row['name'], 'name': 'User model', 'vendor': 'User',
                  'apiKey': 'user-secret', 'url': 'https://user.invalid/v1/chat/completions'}
    document[2]({'models': [user_model], 'availableModels': [row['name']]})
    sync.apply(adapter, sync.plan('workbuddy', settings(row)))
    sync.apply(adapter, {'mode': 'direct'})
    restored = sync._load_document(document[0], document[1])
    assert restored['models'] == [user_model]
    assert restored['availableModels'] == [row['name']]


def test_client_model_flows_to_gateway_sync_and_public_route(inventory, monkeypatch, tmp_path):
    inventory[0]['api_key'] = 'downstream-secret'
    original = group()
    row = gw.save_group(dict(original, client_model='tool-model/v2'), original['id'])
    assert sync.choices('opencode')[0]['client_model'] == 'tool-model/v2'
    target = sync.plan('opencode', settings(row))
    assert target['groups'][0]['name'] == 'coding-main'
    assert target['groups'][0]['client_model'] == 'tool-model/v2'
    adapter = adapter_for('opencode', monkeypatch, tmp_path)
    sync.apply(adapter, target)
    config = sync._load_document(adapter._config_path, None)
    assert 'tool-model/v2' in json.dumps(config)
    assert 'alpha' not in json.dumps(config)
    client = module.app.test_client()
    response = client.get('/v1/models', headers={'Authorization': 'Bearer downstream-secret'})
    assert response.status_code == 200
    assert any(item['id'] == 'tool-model/v2' for item in response.get_json()['data'])


def test_partial_write_failure_can_restore_all_fields(inventory, monkeypatch, tmp_path):
    inventory[0]['api_key'] = 'downstream-secret'
    row = group()
    row = gw.save_group(dict(row, protocol='openai_responses'), row['id'])
    adapter = adapter_for('codex-cli', monkeypatch, tmp_path)
    original_save = adapter._save_auth
    monkeypatch.setattr(adapter, '_save_auth', lambda doc: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError):
        sync.apply(adapter, sync.plan(adapter.name, settings(row)))
    assert 'downstream-secret' in adapter._config_path.read_text()
    monkeypatch.setattr(adapter, '_save_auth', original_save)
    sync.apply(adapter, {'mode': 'direct'})
    assert 'downstream-secret' not in adapter._config_path.read_text()


@pytest.mark.parametrize('origin', ['file:///tmp/x', 'http://user:pass@localhost', 'http://localhost/v1',
                                   'http://localhost?key=secret', 'http://localhost/#x', 'http://localhost:bad'])
def test_invalid_origin_rejected(origin):
    with pytest.raises(ValueError):
        sync.normalize_config('opencode', {'mode': 'gateway', 'base_url': origin, 'group_ids': ['g']})


def test_api_preview_save_import_and_scope(inventory, monkeypatch, tmp_path):
    inventory[0]['api_key'] = 'downstream-secret'
    row = group()
    adapter = adapter_for('opencode', monkeypatch, tmp_path)
    monkeypatch.setattr(module, 'get_backend', lambda name: adapter)
    monkeypatch.setattr(backends, '_adapters', {adapter.name: adapter})
    client = module.app.test_client()
    preview = client.post('/api/backends/opencode/gateway-sync', json=settings(row)).get_json()
    assert preview['valid'] and preview['groups'][0]['credential_ref'] == 'downstream:d'
    assert 'downstream-secret' not in json.dumps(preview) and not list(tmp_path.iterdir())
    assert client.put('/api/backends/opencode/sync-config', json={'gateway_sync': settings(row)}).status_code == 200
    assert not adapter.should_sync(inventory[1], inventory[2]['1'])
    assert not backends._removal_adapters(inventory[1], inventory[2]['1'])
    assert client.post('/api/backends/opencode/switch-provider', json={'vendor_id': 'v'}).status_code == 409
    with module.app.test_request_context():
        assert module._sync_import_apply([{'backend': 'opencode', 'api_key': 'downstream-secret'}]).get_json()['synced'] == 0
    result = backends.preview_push_all()['items'][0]
    assert result['gateway_sync']['mode'] == 'gateway'
    assert 'downstream-secret' not in json.dumps(result)
    inventory[0]['routes'] = []
    assert client.put('/api/backends/opencode/sync-config', json={'gateway_sync': settings(row)}).status_code == 400


@pytest.mark.parametrize('name', ['opencode', 'aider', 'qwencode', 'kimi-code'])
def test_malformed_file_not_overwritten(inventory, monkeypatch, tmp_path, name):
    inventory[0]['api_key'] = 'downstream-secret'
    row = group()
    for key in inventory[2].values():
        key['model_metadata'] = {model: {'context_window': 32768} for model in key['models']}
    adapter = adapter_for(name, monkeypatch, tmp_path)
    path = sync._documents(adapter)[0][0]
    path.write_text('{broken')
    with pytest.raises(ValueError, match='Cannot parse'):
        sync.apply(adapter, sync.plan(adapter.name, settings(row)))
    assert path.read_text() == '{broken'


def test_failed_rotation_restores_old_and_new_owned_credentials(inventory, monkeypatch, tmp_path):
    owner = inventory[0]
    owner['api_key'] = 'downstream-secret'
    row = group()
    row = gw.save_group(dict(row, protocol='openai_responses'), row['id'])
    adapter = adapter_for('codex-cli', monkeypatch, tmp_path)
    target = sync.plan(adapter.name, settings(row))
    sync.apply(adapter, target)
    owner['api_key'] = 'rotated-secret'
    original = adapter._save_auth
    monkeypatch.setattr(adapter, '_save_auth', lambda doc: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError):
        sync.apply(adapter, target)
    assert 'rotated-secret' in adapter._config_path.read_text()
    assert 'downstream-secret' in adapter._auth_path.read_text()
    monkeypatch.setattr(adapter, '_save_auth', original)
    sync.apply(adapter, {'mode': 'direct'})
    assert 'secret' not in adapter._config_path.read_text()
    assert 'secret' not in adapter._auth_path.read_text()


def test_plain_opencode_config_and_user_headers_preserved(inventory, monkeypatch, tmp_path):
    inventory[0]['api_key'] = 'downstream-secret'
    row = group()
    adapter = adapter_for('opencode', monkeypatch, tmp_path)
    plain = tmp_path / 'opencode.json'
    plain.write_text(json.dumps({'providers': {'manual': {'headers': {'X-Tenant': 'keep'}}}}))
    sync.apply(adapter, sync.plan(adapter.name, settings(row)))
    cfg = sync._load_document(plain)
    assert cfg['providers']['manual']['headers'] == {'X-Tenant': 'keep'}
    assert not adapter._config_path.exists()
    sync.apply(adapter, {'mode': 'direct'})
    assert sync._load_document(plain)['providers'] == {'manual': {'headers': {'X-Tenant': 'keep'}}}


def test_gateway_sync_auth_readonly_and_unsupported(inventory, monkeypatch, tmp_path):
    row = group()
    adapter = adapter_for('opencode', monkeypatch, tmp_path)
    monkeypatch.setattr(module, 'get_backend', lambda name: adapter)
    client = module.app.test_client()
    monkeypatch.setenv('AI_SWITCH_ACCESS_TOKEN', 'test-token')
    assert client.get('/api/backends/opencode/gateway-sync').status_code == 401
    headers = {'X-AI-Switch-Token': 'test-token'}
    monkeypatch.setattr(module, 'is_read_only', lambda: True)
    assert client.put('/api/backends/opencode/sync-config', json={'gateway_sync': settings(row)}, headers=headers).status_code == 403
    with pytest.raises(ValueError, match='not supported'):
        sync.normalize_config('cursor-cli', settings(row))
    assert not list(tmp_path.iterdir())


def test_kimi_context_minimum_unknown_and_multiple_groups(inventory, monkeypatch, tmp_path):
    inventory[0]['api_key'] = 'downstream-secret'
    row = group()
    adapter = adapter_for('kimi-code', monkeypatch, tmp_path)
    with pytest.raises(ValueError, match='unavailable'):
        sync.plan(adapter.name, settings(row))
    assert not list(tmp_path.iterdir())
    for key, model, window in [('1', 'alpha', 64000), ('2', 'beta', 32000)]:
        inventory[2][key]['model_metadata'] = {model: {'context_window': window}}
    second = gw.save_group(dict(row, id='', name='other', protocol='anthropic_messages'))
    raw = settings(row)
    raw['group_ids'].append(second['id'])
    raw['default_group_id'] = second['id']
    sync.apply(adapter, sync.plan(adapter.name, raw))
    cfg = sync._load_document(adapter._config_path)
    assert cfg['default_model'] == sync.PREFIX + '-' + second['id']
    assert len(cfg['models']) == 2
    assert all(m['max_context_size'] == 32000 for m in cfg['models'].values())
    # A newly eligible member without a declared window blocks subsequent writes.
    inventory[2]['2']['model_metadata'] = {}
    before = adapter._config_path.read_bytes()
    with pytest.raises(ValueError, match='unavailable'):
        sync.plan(adapter.name, raw)
    assert adapter._config_path.read_bytes() == before


@pytest.mark.parametrize('name', ['aider', 'qwencode', 'kimi-code', 'continue', 'hermes', 'grok-cli'])
def test_added_tools_restore_direct_fields_and_preserve_nested_edits(inventory, monkeypatch, tmp_path, name):
    inventory[0]['api_key'] = 'downstream-secret'
    for key in inventory[2].values():
        key['model_metadata'] = {model: {'context_window': 32768} for model in key['models']}
    row = group()
    adapter = adapter_for(name, monkeypatch, tmp_path)
    path, _, save = sync._documents(adapter)[0]
    originals = {
        'aider': {'model': 'manual/model', 'openai-api-key': 'original-key',
                  'api-key': ['openai=direct-key'], 'openai-api-base': 'http://direct.invalid/v1'},
        'qwencode': {'model': {'name': 'direct'}, 'security': {'auth': {'selectedType': 'openai'}},
                     'modelProviders': {'openai': [{'id': 'direct', 'envKey': 'OPENAI_API_KEY'}]},
                     'env': {'OPENAI_API_KEY': 'direct-key'}},
        'kimi-code': {'default_model': 'direct', 'providers': {'direct': {'type': 'openai_legacy',
                      'env': {'EXTRA': 'keep'}, 'api_key': 'direct-key'}},
                      'models': {'direct': {'provider': 'direct', 'model': 'real-id'}}},
        'continue': {'name': 'User Config', 'version': 1, 'schema': 'v1',
                     'models': [{'name': 'Direct Model', 'provider': 'openai', 'model': 'direct',
                                  'apiBase': 'http://direct.invalid/v1'}]},
        'hermes': {'name': 'User Config', 'model': {'default': 'direct/model', 'provider': 'openrouter',
                    'base_url': 'https://direct.invalid/v1', 'key_env': 'OPENROUTER_API_KEY'},
                   'other': {'keep': True}},
        'grok-cli': {'models': {'default': 'direct'},
                     'model': {'direct': {'model': 'direct-real', 'base_url': 'https://direct.invalid/v1',
                                         'env_key': 'XAI_API_KEY', 'name': 'Direct Model'}}},
    }
    original = originals[name]
    original['nested'] = {'empty': {}, 'deep': {'more': {'value': 'keep'}}, 'array': [{'a': 'b'}]}
    save(copy.deepcopy(original))
    sync.apply(adapter, sync.plan(name, settings(row)))
    cfg = sync._load_document(path)
    cfg['new_user_field'] = {'keep': True}
    save(cfg)
    inventory[0]['api_key'] = 'rotated-secret'
    sync.apply(adapter, sync.plan(name, settings(row)))
    if name == 'hermes':
        env_path = adapter._env_path
        assert 'rotated-secret' in env_path.read_text()
        assert 'downstream-secret' not in env_path.read_text()
        assert 'rotated-secret' not in path.read_text()
    else:
        assert 'rotated-secret' in path.read_text() and 'downstream-secret' not in path.read_text()
    sync.apply(adapter, {'mode': 'direct'})
    restored = sync._load_document(path)
    for key, value in original.items():
        assert restored[key] == value
    assert restored['new_user_field'] == {'keep': True}
    assert 'rotated-secret' not in path.read_text()
    if name == 'hermes':
        assert adapter._env_path.read_text() == ''
        assert stat.S_IMODE(adapter._env_path.stat().st_mode) == 0o600


def test_copilot_gateway_preserves_user_models_and_restores_array_fields(inventory, monkeypatch, tmp_path):
    inventory[0]['api_key'] = 'downstream-secret'
    row = group()
    adapter = adapter_for('copilot-cli', monkeypatch, tmp_path)
    settings_path, _, settings_save = sync._documents(adapter)[0]
    providers_path, _, providers_save = sync._documents(adapter)[1]
    settings_save({'model': 'user/provider', 'user_setting': True})
    providers_save({
        'providers': [{'name': 'user-provider', 'type': 'openai', 'baseUrl': 'http://user.invalid/v1', 'apiKey': 'user-key'}],
        'models': [{'id': 'user-model', 'provider': 'user-provider'}],
        'user_setting': True,
    })
    sync.apply(adapter, sync.plan(adapter.name, settings(row)))
    providers = sync._load_document(providers_path)
    providers['models'].append({'id': 'added-after-sync', 'provider': 'user-provider'})
    providers_save(providers)
    sync.apply(adapter, {'mode': 'direct'})
    restored_settings = sync._load_document(settings_path)
    restored_providers = sync._load_document(providers_path)
    assert restored_settings == {'model': 'user/provider', 'user_setting': True}
    assert restored_providers['providers'] == [{
        'name': 'user-provider', 'type': 'openai', 'baseUrl': 'http://user.invalid/v1', 'apiKey': 'user-key'}]
    assert restored_providers['models'] == [
        {'id': 'user-model', 'provider': 'user-provider'},
        {'id': 'added-after-sync', 'provider': 'user-provider'},
    ]


def test_grok_gateway_config_uses_official_home_and_leaves_legacy_env_direct_sync(inventory, monkeypatch, tmp_path):
    inventory[0]['api_key'] = 'downstream-secret'
    row = group()
    adapter = adapter_for('grok-cli', monkeypatch, tmp_path)
    from backends.grok_cli import GrokCliAdapter
    monkeypatch.setattr(GrokCliAdapter, '_config_dir', property(lambda self: tmp_path / '.grok-cli'))
    legacy = adapter._env_path
    legacy.parent.mkdir()
    legacy.write_text('XAI_API_KEY="direct-secret"\n')
    config_path = tmp_path / 'config.toml'
    config_path.write_text('[models]\ndefault = "direct"\n\n[model.direct]\nmodel = "real-model"\n')
    data.save_backend_config('grok-cli', {'gateway_sync': settings(row)})
    adapter.reconcile()
    assert legacy.read_text() == 'XAI_API_KEY="direct-secret"\n'
    config = sync._load_document(tmp_path / 'config.toml')
    assert config['models']['default'] == sync.PREFIX + '-' + row['id']
    assert config['model'][sync.PREFIX + '-' + row['id']]['api_key'] == 'downstream-secret'
    backups = list(tmp_path.glob('config.toml.aiswitch-*.bak'))
    assert len(backups) == 1 and stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    sync.apply(adapter, {'mode': 'direct'})
    restored = sync._load_document(config_path)
    assert restored['models']['default'] == 'direct'
    assert restored['model']['direct']['model'] == 'real-model'
    assert 'downstream-secret' not in config_path.read_text()


@pytest.mark.parametrize('name', ['aider', 'qwencode'])
def test_added_single_group_tools_reject_multiple_groups(name):
    with pytest.raises(ValueError, match='exactly one'):
        sync.normalize_config(name, {'mode': 'gateway', 'group_ids': ['a', 'b']})

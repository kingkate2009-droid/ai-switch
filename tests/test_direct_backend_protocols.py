"""Direct sync contracts use isolated config files and synthetic inventory."""
import json

import pytest

import backends
from backends.base import BackendAdapter
from core import endpoints


CHAT = 'openai_chat'
RESP = 'openai_responses'
BOTH = {'openclaw', 'opencode', 'qwencode', 'kimi-code', 'workbuddy', 'pi-cli', 'factory-droid', 'kilo', 'crush', 'oh-my-pi', 'deepseek-harness'}
CHAT_ONLY = {'aider', 'cline', 'continue', 'copilot-cli', 'deepseek-tui', 'goose', 'grok-cli', 'hermes', 'trae-work', 'zcode'}
NATIVE = {'antigravity', 'claude-code', 'cursor-cli', 'devin'}


@pytest.mark.parametrize('protocol', [CHAT, RESP])
@pytest.mark.parametrize('with_models', [False, True])
@pytest.mark.parametrize('forced', [False, True])
def test_every_registered_adapter_respects_explicit_vendor_format(monkeypatch, protocol, with_models, forced):
    monkeypatch.setattr(backends, '_adapters', {})
    backends.init_backends()
    registry = backends.get_all()
    assert set(registry) == BOTH | CHAT_ONLY | NATIVE | {'codex-cli', 'cherry-studio', 'cindy'}
    monkeypatch.setattr(BackendAdapter, 'is_installed', lambda self: True)
    monkeypatch.setattr(backends._tls, 'force_keys', {'1:1'} if forced else set(), raising=False)
    key = {'id': '1', 'name': 'key', 'api_key': 'synthetic', 'skip_health_monitoring': True}
    if with_models:
        key.update(models=['demo'], endpoint_capabilities={'demo': {'mode': 'manual', 'selected': [CHAT, RESP]}})
    vendor = {'id': '1', 'provider': 'custom', 'endpoint_type': protocol, 'api_url': 'https://example.invalid/v1'}
    for name, adapter in registry.items():
        expected = name in BOTH or (name in CHAT_ONLY if protocol == CHAT else name == 'codex-cli')
        assert adapter.should_sync(vendor, key) == expected, name
        if adapter.supports_provider_import:
            assert not adapter.supports_byok  # Manual imports never join automatic writes.
            continue
        if with_models:
            assert adapter.models_for_sync(vendor, key) == (['demo'] if expected else []), name
            assert adapter.selected_model_endpoint(vendor, key, 'demo') == (protocol if expected else ''), name


def test_conflicting_model_selection_and_chat_only_host_do_not_downgrade():
    key = {'endpoint_capabilities': {'m': {'mode': 'manual', 'selected': [CHAT]}}}
    assert endpoints.selected_model_endpoint({'endpoint_type': RESP}, key, 'm', 'openclaw') == ''
    assert endpoints.selected_model_endpoint({'endpoint_type': RESP, 'provider': 'freeai'}, {}, 'm', 'openclaw') == ''
    assert endpoints.selected_model_endpoint({'endpoint_type': 'openai'}, key, 'm', 'openclaw') == CHAT


def test_changing_vendor_wire_replaces_stale_classification_not_manual_evidence():
    vendor = {'endpoint_type': RESP}
    state = {'classified': [CHAT]}
    key = {'endpoint_capabilities': {'m': state}}
    assert endpoints.effective_model_endpoints(vendor, key, 'm') == [RESP]
    state.update(mode='manual', selected=[CHAT])
    assert endpoints.effective_model_endpoints(vendor, key, 'm') == []
    state.update(selected=['openai_images'])
    assert endpoints.effective_model_endpoints(vendor, key, 'm') == ['openai_images']


def test_batch_import_same_url_different_protocol_does_not_reconfigure_existing_keys():
    from core.data import batch_import_entries, get_vendors
    rows = [{'api_url': 'https://fixture.invalid/v1', 'api_key': 'fixture-key-' + str(i), 'endpoint_type': ep}
            for i, ep in enumerate([CHAT, RESP, CHAT])]
    assert not batch_import_entries(rows)['errors']
    assert {v['endpoint_type']: [k['api_key'] for k in v['keys']] for v in get_vendors()} == {
        CHAT: ['fixture-key-0', 'fixture-key-2'], RESP: ['fixture-key-1']}


@pytest.mark.parametrize('protocol', [CHAT, RESP])
def test_direct_native_fields(protocol, tmp_path, monkeypatch):
    from backends.openclaw import OpenClawAdapter
    from backends.opencode import OpenCodeAdapter
    from backends.kimi_code import KimiCodeAdapter
    from backends.qwencode import QwenCodeAdapter
    from backends.workbuddy import WorkBuddyAdapter
    vendor = {'id': '1', 'name': 'fixture', 'provider': 'custom', 'endpoint_type': protocol,
              'api_url': 'https://example.invalid/v1'}
    key = {'id': '2', 'name': 'test', 'api_key': 'synthetic', 'models': ['upstream-model'],
           'model_aliases': {'upstream-model': 'display name'}, 'skip_health_monitoring': True}
    responses = protocol == RESP
    assert OpenClawAdapter()._api_type_for_model(vendor, key, 'upstream-model') == (
        'openai-responses' if responses else 'openai-completions')
    monkeypatch.setenv('OPENCODE_CONFIG_DIR', str(tmp_path))
    oc = OpenCodeAdapter()
    doc = {'provider': oc._build_provider_blocks(vendor, key, 'fixture')}
    oc._save_config(doc)
    cfg = json.loads(oc._config_path.read_text())['providers']['fixture']
    assert cfg['package'] == '@opencode/ai/providers/openai-compatible' + ('/responses' if responses else '')
    assert cfg['models']['upstream-model'] == {'modelID': 'upstream-model', 'name': 'display name'}
    kimi = {}
    KimiCodeAdapter()._upsert_provider_models(kimi, vendor, key)
    provider = next(iter(kimi['models'].values()))['provider']
    assert kimi['providers'][provider]['type'] == ('openai_responses' if responses else 'openai_legacy')
    qwen = {'env': {}}
    QwenCodeAdapter()._replace_vendor_models(qwen, vendor, key)
    entry, = qwen['modelProviders']['openai']
    assert entry['id'] == 'upstream-model' and qwen['env'][entry['envKey']] == key['api_key']
    assert entry['wireApi'] == ('responses' if responses else 'chat-completions')
    buddy = {'models': [{'id': 'user-owned'}]}
    WorkBuddyAdapter()._upsert_models(buddy, vendor, key)
    WorkBuddyAdapter()._upsert_models(buddy, vendor, key)
    user, entry = buddy['models']
    assert user == {'id': 'user-owned'} and entry['id'] == 'upstream-model'
    assert entry['url'] == vendor['api_url'] + ('' if responses else '/chat/completions')
    assert entry.get('api') == ('openai-responses' if responses else None)

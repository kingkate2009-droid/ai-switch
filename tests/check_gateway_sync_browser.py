"""Optional isolated Chrome acceptance: python tests/check_gateway_sync_browser.py."""
import isolation  # noqa: F401 -- before application imports
import json
import os
from pathlib import Path
import tempfile
import threading

import pytest
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

import app as module
import backends
from core import data, gateway_sync
from test_gateway import inventory, group
from test_gateway_sync import adapter_for, settings


def main(name='opencode'):
    with tempfile.TemporaryDirectory(prefix='gateway-sync-browser-', dir=os.environ.get('TMPDIR')) as temporary:
        with pytest.MonkeyPatch.context() as patch:
            owner, _, keys, _ = inventory.__wrapped__(patch)
            owner['api_key'] = 'downstream-secret'
            for key in keys.values():
                key['model_metadata'] = {model: {'context_window': 32768} for model in key['models']}
            row = group()
            root = Path(temporary)
            adapter = adapter_for(name, patch, root)
            patch.setattr(adapter, 'get_status', lambda: {'installed': True, 'running': False})
            patch.setattr(adapter, 'get_version', lambda: 'isolated-test')
            if name == 'opencode':
                patch.setattr(adapter, '_apply_running_server', lambda *a: {})
            patch.setattr(backends, '_adapters', {adapter.name: adapter})
            path, _, save = gateway_sync._documents(adapter)[0]
            if name == 'copilot-cli':
                provider_path, _, provider_save = gateway_sync._documents(adapter)[1]
                provider_save({'providers': [{'name': 'manual', 'type': 'openai', 'baseUrl': 'http://manual.invalid/v1', 'apiKey': 'user-secret'}],
                               'models': [{'id': 'manual-model', 'provider': 'manual'}]})
            else:
                provider_path = None
            if name == 'continue':
                original = {'name': 'User Config', 'version': 1, 'schema': 'v1',
                            'models': [{'name': 'manual/model', 'provider': 'openai',
                                        'model': 'manual/model', 'apiKey': 'user-secret'}]}
            elif name == 'workbuddy':
                original = {'models': [{'id': 'manual/model', 'name': 'Manual model',
                                        'vendor': 'User', 'apiKey': 'user-secret',
                                        'url': 'https://direct.invalid/v1/chat/completions'}],
                            'availableModels': ['manual/model'], 'custom_setting': 'keep'}
            elif name == 'hermes':
                original = {'custom_setting': 'keep', 'model': {'default': 'manual/model',
                            'provider': 'openrouter', 'key_env': 'OPENROUTER_API_KEY'}}
                adapter._env_path.write_text('USER_DEFINED_SECRET=direct-secret\n')
            elif name == 'grok-cli':
                original = {'custom_setting': 'keep', 'models': {'default': 'manual'},
                            'model': {'manual': {'model': 'manual/model',
                                                 'base_url': 'https://direct.invalid/v1',
                                                 'env_key': 'XAI_API_KEY'}}}
            else:
                original = {'custom_setting': 'keep', 'model': {'name': 'manual/model'} if name == 'qwencode' else 'manual/model'}
            save(original)
            data.save_backend_config(adapter.name, {'sync_vendors': ['anthropic']})
            server = make_server('127.0.0.1', 0, module.app, threaded=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(channel=os.environ.get('CHAT_BROWSER_CHANNEL', 'chrome'), headless=True)
                    page = browser.new_page(viewport={'width': 1280, 'height': 900})
                    errors = []
                    page.on('pageerror', lambda e: errors.append(str(e)))
                    page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(
                        ('http://127.0.0.1:', 'data:', 'blob:')) else route.abort())
                    page.add_init_script("localStorage.setItem('aiswitch_onboarding_skip', '1')")
                    page.goto(f'http://127.0.0.1:{server.server_port}/')
                    page.evaluate('(name) => showBackendDetail(name)', name)
                    page.locator('#syncTabBtn').wait_for()
                    page.locator('#syncTabBtn').click()
                    page.locator('#gatewaySyncMode').wait_for()
                    page.locator('#gatewaySyncMode').select_option('gateway')
                    assert page.locator('#directSyncFields').is_hidden()
                    page.locator('.gateway-group-cb').check()
                    page.locator('#gatewaySyncFields .btn').click()
                    page.wait_for_function("document.getElementById('gatewaySyncPreview').textContent.includes('downstream:d')")
                    assert 'downstream-secret' not in page.locator('#gatewaySyncPreview').inner_text()
                    assert not list(root.glob('*.bak'))
                    page.locator('#backendConfigPane .btn-primary').click()
                    page.wait_for_function("_currentBackendData.config.gateway_sync?.mode === 'gateway'")
                    cfg = gateway_sync._load_document(path)
                    assert 'coding-main' in json.dumps(cfg)
                    if name == 'hermes':
                        assert 'downstream-secret' not in json.dumps(cfg)
                        assert gateway_sync._load_env_document(adapter._env_path)['AI_SWITCH_GATEWAY_KEY'] == 'downstream-secret'
                    if name == 'continue':
                        assert any(model['name'] == 'manual/model' for model in cfg['models'])
                    elif name == 'grok-cli':
                        assert cfg['custom_setting'] == 'keep' and 'manual' in cfg['model']
                    else:
                        assert cfg['custom_setting'] == 'keep'
                    assert len(list(root.glob('*.bak'))) == (2 if name in ('hermes', 'copilot-cli') else 1)
                    if name == 'copilot-cli':
                        provider_cfg = gateway_sync._load_document(provider_path)
                        assert any(m['provider'].startswith('aiswitch-gateway-') for m in provider_cfg['models'])
                    assert data.get_backend_config(name)['sync_vendors'] == ['anthropic']
                    # Reload the editor from persisted configuration.
                    page.locator('#syncTabBtn').click()
                    page.locator('#gatewaySyncMode').wait_for()
                    page.wait_for_function("document.getElementById('gatewaySyncMode').value === 'gateway'")
                    page.wait_for_function("document.querySelector('.gateway-group-cb')?.checked === true")
                    assert page.locator('.gateway-group-cb').is_checked()
                    if name == 'aider':
                        page.locator('#gatewaySyncMode').select_option('model')
                        page.locator('#gatewayModelOwner').select_option('d')
                        page.locator('#gatewayModelId').fill('be')
                        page.wait_for_function("document.querySelector('#gatewayModelHints option')?.value === 'beta'")
                        page.locator('#gatewayModelId').fill('beta')
                        page.locator('#gatewaySyncFields .btn').click()
                        page.wait_for_function("document.querySelector('#gatewaySyncPreview').textContent.includes('beta')")
                        page.locator('#backendConfigPane .btn-primary').click()
                        page.wait_for_function("_currentBackendData.config.gateway_sync?.model_target?.model === 'beta'")
                        page.wait_for_function("document.querySelector('#gatewaySyncMode')?.value === 'model' && document.querySelector('#gatewayModelOwner')?.value === 'd'")
                        assert gateway_sync._load_document(path)['model'] == 'openai/beta'
                    page.set_viewport_size({'width': 390, 'height': 844})
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.locator('#gatewaySyncMode').select_option('direct')
                    page.locator('#backendConfigPane button[onclick^="saveSyncConfig"]').click()
                    page.wait_for_function("_currentBackendData && (!_currentBackendData.config.gateway_sync || _currentBackendData.config.gateway_sync.mode === 'direct')")
                    cfg = gateway_sync._load_document(path)
                    if name == 'continue':
                        assert cfg['models'] == original['models']
                        assert cfg['name'] == original['name'] and cfg['schema'] == original['schema']
                    elif name == 'workbuddy':
                        assert cfg['models'] == original['models']
                        assert cfg['availableModels'] == original['availableModels']
                        assert cfg['custom_setting'] == 'keep'
                    elif name == 'hermes':
                        assert cfg['model'] == original['model'] and cfg['custom_setting'] == 'keep'
                        assert gateway_sync._load_env_document(adapter._env_path)['USER_DEFINED_SECRET'] == 'direct-secret'
                    elif name == 'grok-cli':
                        assert cfg['model'] == original['model'] and cfg['custom_setting'] == 'keep'
                    elif name == 'copilot-cli':
                        provider_cfg = gateway_sync._load_document(provider_path)
                        assert provider_cfg['models'] == [{'id': 'manual-model', 'provider': 'manual'}]
                        assert provider_cfg['providers'][0]['name'] == 'manual'
                    else:
                        assert cfg['model'] == original['model'] and cfg['custom_setting'] == 'keep'
                    assert 'downstream-secret' not in json.dumps(cfg)
                    assert not errors, errors
                    browser.close()
                    print(json.dumps({'result': 'passed', 'tool': name, 'checks': ['select group', 'secret-free preview',
                        'backup on save', 'persisted selection', 'direct vendor preference kept',
                        'restore direct fields', '390px layout', 'no page errors'], 'real_provider_calls': 0}))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(2)


if __name__ == '__main__':
    for tool in ('opencode', 'aider', 'qwencode', 'kimi-code', 'continue', 'hermes', 'grok-cli', 'copilot-cli', 'workbuddy'):
        main(tool)

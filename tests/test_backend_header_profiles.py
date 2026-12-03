"""Header-template API and persistence tests in conftest's temporary HOME."""
import pytest

import app as server
from core import data
from core.backend_headers import CATALOG, get_header_profile, validate_headers


def test_profiles_cover_every_registered_backend():
    client = server.app.test_client()
    response = client.get('/api/backend-header-profiles')
    assert response.status_code == 200
    profiles = response.get_json()['profiles']
    assert {p['name'] for p in profiles} == set(server.get_all_backends())
    assert set(server.get_all_backends()) <= set(CATALOG)
    for profile in profiles:
        assert profile['sources']
        validate_headers(profile['headers'])


@pytest.mark.parametrize('name', ['pi-cli', 'factory-droid', 'kilo', 'crush', 'oh-my-pi', 'deepseek-harness', 'deepseek-tui'])
def test_new_coding_backends_have_explicit_empty_header_profiles(name):
    profile = get_header_profile(name)
    assert profile['headers'] == {}
    assert profile['sources']


def test_edit_delete_and_empty_template_preserve_other_engine_config():
    client = server.app.test_client()
    data.save_backend_config('codex-cli', {'disabled': True, 'sync_vendors': ['openai']})
    assert client.get('/api/backends/codex-cli/request-headers').get_json()['headers']['originator'] == 'codex_cli_rs'
    headers = {'User-Agent': 'my-client/2.0', 'X-Custom': 'value'}
    response = client.put('/api/backends/codex-cli/request-headers', json={'headers': headers})
    assert response.status_code == 200
    assert client.get('/api/backends/codex-cli/request-headers').get_json()['headers'] == headers
    assert data.get_backend_config('codex-cli')['disabled'] is True
    assert data.get_backend_config('codex-cli')['sync_vendors'] == ['openai']
    for name, value in CATALOG['opencode']['headers'].items():
        assert get_header_profile('opencode')['headers'][name] == value
    assert get_header_profile('opencode')['headers']['User-Agent'].startswith('opencode/ai-switch/')
    response = client.put('/api/backends/codex-cli/request-headers', json={'headers': {}})
    assert response.get_json()['headers'] == {}
    assert get_header_profile('codex-cli')['customized'] is True
    assert get_header_profile('codex-cli')['defaults']['originator'] == 'codex_cli_rs'


@pytest.mark.parametrize('headers', [[], {'bad name': 'x'}, {'X-A': 'a\r\nb'},
                                    {'X-A': 'a', 'x-a': 'b'}, {'X-A': 4},
                                    {'User-Agent': ''}, {'X-A': '   '}])
def test_invalid_headers_are_rejected_without_changing_saved_profile(headers):
    client = server.app.test_client()
    before = get_header_profile('opencode')['headers']
    response = client.put('/api/backends/opencode/request-headers', json={'headers': headers})
    assert response.status_code == 400
    assert get_header_profile('opencode')['headers'] == before


def test_unknown_engine_and_missing_payload():
    client = server.app.test_client()
    assert client.get('/api/backends/no-such-engine/request-headers').status_code == 404
    assert client.put('/api/backends/opencode/request-headers', json={}).status_code == 400


def test_vendor_saved_headers_reach_probe_session_and_opencode(monkeypatch):
    import threading
    from unittest.mock import Mock
    from core import providers
    from backends.opencode import OpenCodeAdapter
    monkeypatch.setattr(server, 'reconcile_all_async', Mock())
    monkeypatch.setattr(server, 'reconcile_all', Mock())
    monkeypatch.setattr(providers, '_session_local', threading.local())
    monkeypatch.setattr(providers, '_extra_headers', threading.local())
    client = server.app.test_client()
    created = client.post('/api/vendors', json={
        'name': 'header-import-test', 'provider': 'openai', 'api_url': 'https://example.invalid/v1',
        'headers': {'X-Existing': 'keep'},
    })
    assert created.status_code == 201
    vid = created.get_json()['id']
    imported = {'X-Existing': 'keep', **get_header_profile('cline')['headers']}
    response = client.put(f'/api/vendors/{vid}', json={'headers': imported})
    assert response.status_code == 200
    vendor = data.get_vendor(vid)
    assert data.vendor_headers(vendor) == imported
    providers.set_extra_headers(data.vendor_headers(vendor))
    session = providers._new_session()
    for name, value in imported.items():
        assert session.headers[name] == value
    block = {}
    OpenCodeAdapter._apply_vendor_headers(block, vendor)
    assert block['options']['headers'] == imported
    session.close()


def test_legacy_blank_user_agent_resolves_without_overwriting_custom_values(monkeypatch):
    from core import backend_headers as headers
    monkeypatch.setattr(headers, '_installed_version', lambda _: '1.2.3')
    monkeypatch.setattr(headers, 'get_backend_config', lambda _: {
        'request_headers': {'user-agent': '', 'originator': 'my-client', 'X-Empty': ''}})
    profile = headers.get_header_profile('codex-cli')
    assert profile['headers']['user-agent'].startswith('codex_cli_rs/1.2.3 ')
    assert profile['headers']['originator'] == 'my-client'
    assert 'X-Empty' not in profile['headers']
    assert profile['version_source'] == 'installed'


def test_release_fallbacks_have_real_values_and_sources(monkeypatch):
    from core import backend_headers as headers
    monkeypatch.setattr(headers, '_installed_version', lambda _: '')
    monkeypatch.setattr(headers, 'get_backend_config', lambda _: {})
    for name, (_, version, source) in headers.VERSION_DEFAULTS.items():
        profile = headers.get_header_profile(name)
        assert version in profile['headers']['User-Agent']
        assert profile['version_source'] == 'reviewed_release'
        assert source in profile['sources']
        assert all(v.strip() and '<version>' not in v for v in profile['headers'].values())


def test_imported_codex_headers_are_sent_over_http(monkeypatch):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from core import providers
    from core import backend_headers as headers
    monkeypatch.setattr(headers, '_installed_version', lambda _: '1.2.3')
    monkeypatch.setattr(headers, 'get_backend_config', lambda _: {})
    monkeypatch.setattr(providers, '_session_local', threading.local())
    monkeypatch.setattr(providers, '_extra_headers', threading.local())
    seen = []

    class Echo(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(dict(self.headers))
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'data': [{'id': 'test-model'}]}).encode())

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(('127.0.0.1', 0), Echo)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        imported = headers.get_header_profile('codex-cli')['headers']
        providers.set_extra_headers(imported)
        models, error, ok = providers.scan_models_with_status(
            'openai_chat', f'http://127.0.0.1:{http.server_port}/v1', 'test-key')
        assert ok, error
        assert models
        assert seen
        for request_headers in seen:
            assert request_headers['User-Agent'] == imported['User-Agent']
            assert request_headers['originator'] == imported['originator']
            assert request_headers['Authorization'] == 'Bearer test-key'
    finally:
        providers._new_session().close()
        http.shutdown()
        http.server_close()
        thread.join(timeout=2)

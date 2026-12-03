"""Official import-contract fixtures only: isolated HOME, synthetic secrets.

These tests never launch a native client or contact an upstream provider.
"""
import base64
from copy import deepcopy
import json
import threading
from urllib.parse import parse_qs, urlsplit

import pytest

import backends
from app import app
from backends.cherry_studio import CherryStudioAdapter
from backends.cindy import CindyAdapter
from core import data, desktop_imports as imports


def inventory(protocol='openai_chat', **changes):
    vendor = data.add_vendor('中文 fixture', 'custom', 'https://example.invalid/v1', protocol)
    key = data.add_key(vendor['id'], 'fixture-key', 'FAKE-EXAMPLE-KEY')
    data.update_key_data(vendor['id'], key['id'], models=['actual-id'],
                         model_aliases={'actual-id': '显示别名'}, skip_health_monitoring=True, **changes)
    return data.get_vendor(vendor['id']), data.get_key(vendor['id'], key['id'])


def decode(url):
    parts = urlsplit(url)
    params = parse_qs(parts.query)
    assert set(params) == {'v', 'data'} and params['v'] == ['1']
    encoded, = params['data']
    return json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))


@pytest.mark.parametrize('protocol,kind', [('openai_chat', 'openai'),
    ('openai_responses', 'openai-response'), ('anthropic_messages', 'anthropic')])
def test_cherry_protocol_and_stable_provider_identity(protocol, kind):
    v, k = inventory(protocol)
    before = deepcopy(data._load_data())
    result = imports.export_provider('cherry-studio', v['id'], k['id'], protocol)
    assert result['requires_client_confirmation'] and 'file' not in result
    assert result['url'].startswith('cherrystudio://providers/api-keys?')
    payload = decode(result['url'])
    assert set(payload) == {'id', 'name', 'apiKey', 'type', 'baseUrl'}
    assert payload['type'] == kind and payload['apiKey'] == k['api_key']
    assert payload['name'] == '中文 fixture · fixture-key'
    assert payload['baseUrl'] == ('https://example.invalid' if kind == 'anthropic' else v['api_url'])
    assert imports.export_provider('cherry-studio', v['id'], k['id'], protocol) == result
    assert data._load_data() == before


def test_cindy_multi_runtime_headers_aliases_and_manual_inventory():
    v, k = inventory('openai')
    selected = list(imports.PROTOCOLS)
    data.update_key_data(v['id'], k['id'], models_manual=True, fetch_models=False,
                         endpoint_capabilities={'actual-id': {'mode': 'manual', 'selected': selected}},
                         disabled_models=['actual-id'])
    data.update_vendor(v['id'], headers={'X-Tenant': 'fixture-only'})
    before = deepcopy(data._load_data())
    result = imports.export_provider('cindy', v['id'], k['id'])
    payload = decode(result['url'])
    assert payload == result['file']
    assert set(payload) == {'kind', 'name', 'auth', 'endpoints'}
    assert payload['auth'] == {'method': 'apiKey', 'apiKey': 'FAKE-EXAMPLE-KEY'}
    assert {e['protocol'] for e in payload['endpoints']} == {p[0] for p in imports.PROTOCOLS.values()}
    for endpoint in payload['endpoints']:
        assert endpoint['models'] == [{'id': 'actual-id', 'name': '显示别名'}]
        assert endpoint['headers'] == {'X-Tenant': 'fixture-only'}
    assert data._load_data() == before


@pytest.mark.parametrize('protocol', list(imports.PROTOCOLS))
def test_no_inventory_is_valid_without_invented_models(protocol):
    v, k = inventory(protocol)
    data.update_key_data(v['id'], k['id'], models=[])
    payload = imports.export_provider('cindy', v['id'], k['id'])['file']
    assert len(payload['endpoints']) == 1 and 'models' not in payload['endpoints'][0]


@pytest.mark.parametrize('patch', [dict(enabled=False), dict(archived=True),
    dict(api_key=''), dict(sync_models=[]), dict(endpoint_capabilities={'actual-id': {'mode': 'manual', 'selected': []}})])
def test_disabled_archived_empty_or_deselected_keys_are_not_exported(patch):
    v, k = inventory()
    data.update_key_data(v['id'], k['id'], **patch)
    assert not imports.choices('cindy')
    with pytest.raises(ValueError):
        imports.export_provider('cindy', v['id'], k['id'])


def test_opt_out_preserved_but_known_unhealthy_not_exported(monkeypatch):
    v, k = inventory()
    from core import health_checker
    monkeypatch.setattr(health_checker, 'health_monitoring_enabled', lambda: True)
    monkeypatch.setattr(imports, 'get_health_cache_snapshot', lambda: {f'{v["id"]}:{k["id"]}': {'healthy': False}})
    assert imports.choices('cindy')
    data.update_key_data(v['id'], k['id'], skip_health_monitoring=False)
    assert not imports.choices('cindy')
    with pytest.raises(ValueError):
        imports.export_provider('cindy', v['id'], k['id'])


@pytest.mark.parametrize('url', ['file:///private', 'https://user:pass@example.invalid/v1',
    'https://example.invalid/v1?secret=bad', 'https://example.invalid/v1#bad', 'https://example.invalid:bad/v1'])
def test_invalid_urls_fail_closed_without_echoing_input(url):
    v, k = inventory()
    data.update_vendor(v['id'], api_url=url)
    assert not imports.choices('cindy')
    with pytest.raises(ValueError, match='No compatible'):
        imports.export_provider('cindy', v['id'], k['id'])


def test_non_chat_inventory_and_cherry_custom_headers_are_explicitly_rejected():
    v, k = inventory('openai_images')
    assert not imports.choices('cindy')
    data.update_vendor(v['id'], endpoint_type='openai_chat', headers={'X-Tenant': 'fixture-secret'})
    assert not imports.choices('cherry-studio')
    with pytest.raises(ValueError, match='custom headers'):
        imports.export_provider('cherry-studio', v['id'], k['id'], 'openai_chat')
    assert imports.choices('cindy')


def test_large_cindy_inventory_uses_file_without_truncating():
    v, k = inventory()
    models = ['actual-' + str(i) for i in range(257)]
    data.update_key_data(v['id'], k['id'], models=models)
    result = imports.export_provider('cindy', v['id'], k['id'])
    assert result['url'] is None
    assert [m['id'] for m in result['file']['endpoints'][0]['models']] == models


@pytest.mark.parametrize('patch', [dict(models=['x' * 257]),
    dict(model_aliases={'actual-id': 'x' * 257}), dict(api_key='x\nsecret'), dict(api_key='x' * 4097)])
def test_cindy_parser_bounds_fail_without_secret_in_error(patch):
    v, k = inventory()
    data.update_key_data(v['id'], k['id'], **patch)
    with pytest.raises(ValueError) as exc:
        imports.export_provider('cindy', v['id'], k['id'])
    assert 'FAKE-EXAMPLE-KEY' not in str(exc.value) and 'x\nsecret' not in str(exc.value)


def test_api_confirmation_auth_readonly_and_choices_never_contain_payloads():
    v, k = inventory()
    client = app.test_client()
    path = '/api/backends/cindy/provider-import'
    options = client.get(path)
    assert options.status_code == 200 and options.headers['Cache-Control'] == 'no-store'
    assert 'FAKE-EXAMPLE-KEY' not in options.text
    assert options.json['items'][0]['protocols'] == ['openai_chat']
    body = dict(vendor_id=v['id'], key_id=k['id'])
    assert client.post(path, json=body).status_code == 400
    assert client.post(path, json={**body, 'confirm': 1}).status_code == 400
    assert client.post(path, json={**body, 'confirm': True, 'api_key': 'ignored'}).status_code == 400
    data.update_settings(access_token='fixture-local-auth')
    assert client.get(path).status_code == 401
    assert client.post(path, json={**body, 'confirm': True}).status_code == 401
    headers = {'X-AI-Switch-Token': 'fixture-local-auth'}
    result = client.post(path, json={**body, 'confirm': True}, headers=headers)
    assert result.status_code == 200 and decode(result.json['url'])['auth']['apiKey'] == k['api_key']
    assert result.headers['Cache-Control'] == 'no-store'
    assert result.headers['Referrer-Policy'] == 'no-referrer'
    data.update_settings(read_only=True)
    assert client.post(path, json={**body, 'confirm': True}, headers=headers).status_code == 403
    assert client.get(path, headers=headers).status_code == 200
    assert client.get('/api/backends/opencode/provider-import', headers=headers).status_code == 404


def test_manual_adapters_never_write_or_claim_push_success(monkeypatch):
    adapters = {a.name: a for a in (CherryStudioAdapter(), CindyAdapter())}
    monkeypatch.setattr(backends, '_adapters', adapters)
    for adapter in adapters.values():
        monkeypatch.setattr(adapter, 'is_installed', lambda: True)
        monkeypatch.setattr(adapter, 'reconcile', lambda: pytest.fail('must not reconcile desktop databases'))
        assert not adapter.should_sync({}, {})
        assert adapter.config_files == []
    plan = backends.preview_push_all()
    assert all(row['reason'] == 'manual_import' and row['action'] == 'skip' for row in plan['items'])
    result = backends.reconcile_all()
    assert set(result) == set(adapters)
    assert all(r['skipped'] and not r['ok'] and r['error'] == 'manual_import' for r in result.values())


def test_browser_confirm_cancel_download_and_cleanup(monkeypatch):
    from werkzeug.serving import make_server
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    inventory()
    server = make_server('127.0.0.1', 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    posts = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            page = browser.new_page(locale='zh-CN', accept_downloads=True)
            page.add_init_script("localStorage.setItem('aiswitch_onboarding_skip','1')")
            page.route('https://**/*', lambda route: route.abort())
            page.on('request', lambda request: posts.append(request.url)
                    if request.method == 'POST' and '/provider-import' in request.url else None)
            page.goto(f'http://127.0.0.1:{server.server_port}/', wait_until='domcontentloaded')
            page.evaluate("showBackendDetail('cindy')")
            page.locator('#desktopImportChoice').wait_for()
            assert page.locator('#desktopImportOpen').count() == 0
            cancel = lambda dialog: dialog.dismiss()
            page.on('dialog', cancel)
            page.locator('#desktopImportGenerate').click()
            assert posts == []
            page.remove_listener('dialog', cancel)
            page.on('dialog', lambda dialog: dialog.accept())
            page.locator('#desktopImportGenerate').click()
            page.locator('#desktopImportOpen').wait_for()
            assert len(posts) == 1
            url = page.locator('#desktopImportOpen').get_attribute('href')
            assert decode(url)['endpoints'][0]['models'] == [{'id': 'actual-id', 'name': '显示别名'}]
            with page.expect_download() as download:
                page.locator('#desktopImportDownload').click()
            assert json.loads(__import__('pathlib').Path(download.value.path()).read_text()) == decode(url)
            page.evaluate('closeBackendDetail()')
            assert page.locator('#desktopImportOpen').count() == 0
            assert page.evaluate('_desktopImportBlob') is None
            page.evaluate("showBackendDetail('cherry-studio')")
            page.locator('#desktopImportChoice').wait_for()
            page.locator('#desktopImportGenerate').click()
            page.locator('#desktopImportOpen').wait_for()
            assert decode(page.locator('#desktopImportOpen').get_attribute('href'))['type'] == 'openai'
            assert page.evaluate("Object.keys(localStorage).some(k => String(localStorage.getItem(k)).includes('FAKE-EXAMPLE-KEY'))") is False
            page.evaluate('closeBackendDetail()')
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)

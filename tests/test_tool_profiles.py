import json

import pytest
import backends
from app import app
from core import data, gateway, gateway_sync as sync, tool_profiles as profiles
from test_gateway import inventory
from test_gateway_sync import adapter_for


@pytest.fixture
def tools(inventory, tmp_path, monkeypatch):
    inventory[0]['api_key'] = 'downstream-secret'
    monkeypatch.setattr(backends, '_adapters', {n: adapter_for(n, monkeypatch, tmp_path) for n in ('aider', 'qwencode')})
    paths = {}
    for name, adapter in backends.get_all().items():
        path, _, save = sync._documents(adapter)[0]
        paths[name] = path
        save({'custom': 'preserve', 'model': 'manual' if name == 'aider' else {'name': 'manual'}})
        data.save_backend_config(name, {'sync_vendors': ['v'], 'headers': {'X-Client': 'custom'}})
    return paths


def command(action, **body):
    return profiles.change(dict(action=action, revision=profiles._load()['revision'], **body))


def save(label):
    row = gateway.save_group(dict(name=label, downstream_id='d', protocol='openai_chat', strategy='priority',
                                  members=[{'vendor_id': 'v', 'key_id': '1', 'model': 'alpha'}]))
    return command('save', groups={n: row['id'] for n in backends.get_all()}, name=label)['id']


def switch(ident):
    preview = command('preview', id=ident)
    return command('apply', id=ident, confirmed=True, token=preview['token'])


def test_catalog_skips_unneeded_probes_and_rechecks_next_request(tools, inventory, monkeypatch):
    from test_gateway import group
    with monkeypatch.context() as m:
        m.setattr(profiles, '_tool', lambda name: pytest.fail('unnecessary install probe'))
        assert profiles.catalog()['tools'] == {}
    group()
    calls = []
    original = gateway.candidates
    def count(*args):
        calls.append(1)
        return original(*args)
    monkeypatch.setattr(gateway, 'candidates', count)
    assert set(profiles.catalog()['tools']) == set(tools)
    assert len(calls) == 1
    inventory[0]['enabled'] = False
    assert not profiles.catalog()['tools'] and len(calls) == 2


def test_two_profiles_restore_both_tools_after_reload(tools, tmp_path):
    low, high = save('low'), save('high')
    preview = command('preview', id=low)
    assert not list(tmp_path.glob('*.bak'))
    assert set(preview['tools']) == set(tools)
    assert switch(low)['active'] == low
    for path in tools.values():
        assert 'low' in path.read_text()
    assert switch(high)['active'] == high
    for path in tools.values():
        assert 'high' in path.read_text()
    state = profiles.catalog()
    assert 'downstream-secret' not in json.dumps([state, preview, profiles._load()])
    data._invalidate_doc_cache()
    assert switch(None)['active'] is None
    for name, path in tools.items():
        assert 'manual' in path.read_text() and 'preserve' in path.read_text()
        assert 'downstream-secret' not in path.read_text()
        assert data.get_backend_config(name) == {'sync_vendors': ['v'], 'headers': {'X-Client': 'custom'}}
    command('delete', id=high)
    assert list(profiles.catalog()['profiles']) == [low]


def test_apply_blocks_stale_snapshot_and_revoked_group(tools, inventory):
    ident = save('shared')
    token = command('preview', id=ident)['token']
    tools['aider'].write_text('model: edited\n')
    with pytest.raises(profiles.Conflict, match='stale_preview'):
        command('apply', id=ident, confirmed=True, token=token)
    inventory[0]['enabled'] = False
    with pytest.raises(ValueError):
        switch(ident)
    assert tools['aider'].read_text() == 'model: edited\n'


def test_restore_after_revocation_retains_manual_edits(tools, inventory):
    ident = save('shared')
    switch(ident)
    inventory[0]['enabled'] = False
    response = app.test_client().put('/api/backends/aider/sync-config', json={'disabled':True})
    assert response.status_code == 409 and not data.get_backend_config('aider').get('disabled')
    path = tools['aider']
    path.write_text(path.read_text().replace('openai/shared', 'edited-model') + 'personal: yes\n')
    switch(None)
    assert 'edited-model' in path.read_text() and 'personal:' in path.read_text()
    assert 'downstream-secret' not in path.read_text()
    assert 'manual' in tools['qwencode'].read_text()


def test_mid_write_failure_rolls_back_or_requires_recovery(tools, monkeypatch):
    ident = save('shared')
    original = sync.apply
    def fail_second(adapter, target):
        if adapter.name == 'qwencode':
            raise OSError('private-details')
        return original(adapter, target)
    with monkeypatch.context() as m:
        m.setattr(sync, 'apply', fail_second)
        with pytest.raises(profiles.Conflict, match='restore_required'):
            switch(ident)
        assert profiles.catalog()['recovery']
    switch(None)
    assert not profiles.catalog()['recovery']
    assert all('manual' in p.read_text() for p in tools.values())
    def fail_switch_only(adapter, target):
        if adapter.name == 'qwencode' and target['mode'] != 'direct':
            raise OSError('private-details')
        return original(adapter, target)
    monkeypatch.setattr(sync, 'apply', fail_switch_only)
    with pytest.raises(profiles.Conflict, match='rolled_back'):
        switch(ident)
    assert all('manual' in p.read_text() for p in tools.values())
    assert not profiles.catalog()['recovery']


def test_profile_api_requires_confirmation_and_revision(tools):
    client = app.test_client()
    path = '/api/tool-profiles'
    ident = save('shared')
    revision = client.get(path).json['revision']
    body = dict(action='preview', id=ident, revision=revision)
    result = client.post(path, json=body)
    assert result.status_code == 200 and 'downstream-secret' not in result.text
    assert client.post(path, json=dict(body, revision=revision-1)).status_code == 409
    assert client.post(path, json=dict(body, action='apply', token=result.json['token'])).status_code == 400
    assert all('manual' in p.read_text() for p in tools.values())


def test_profile_browser_and_monitor_retry(tools, monkeypatch):
    import threading
    from werkzeug.serving import make_server
    playwright = pytest.importorskip('playwright.sync_api')
    for adapter in backends.get_all().values():
        monkeypatch.setattr(adapter, 'get_status', lambda: {'installed': True, 'running': False})
        monkeypatch.setattr(adapter, 'get_version', lambda: 'test')
    from test_gateway import group
    gid = group()['id']
    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            page = browser.new_page()
            page.set_default_timeout(8000)
            page.add_init_script("localStorage.setItem('aiswitch_onboarding_skip','1')")
            page.on('dialog', lambda d: d.accept())
            origin = f'http://127.0.0.1:{server.server_port}'
            page.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin + '/') else r.abort())
            page.goto(origin)
            page.evaluate("switchView('backends')")
            page.locator('#toolProfiles summary').click()
            page.locator('#profileName').fill('Team & local')
            for name in tools:
                page.locator(f'#profileOptions select[data-tool="{name}"]').select_option(gid)
            page.locator('#profileSave').click()
            assert page.locator('#profileApply').is_hidden()
            page.locator('#profileList p button').first.click()
            page.locator('#profileApply').wait_for()
            text = page.locator('#profilePreview').inner_text()
            assert all(name in text for name in tools) and 'downstream-secret' not in text
            assert all('manual' in path.read_text() for path in tools.values())
            page.locator('#profileApply').click()
            page.locator('#profileList > button').click()
            assert all('coding-main' in path.read_text() for path in tools.values())
            page.locator('#profileApply').click()
            page.wait_for_function("!document.querySelector('#profileList > button')")
            assert all('manual' in path.read_text() for path in tools.values())
            page.route('**/api/health/monitor/status', lambda r: r.fulfill(json={'state':'storage_unavailable'}), times=1)
            page.evaluate("switchView('health')")
            page.wait_for_function("document.getElementById('hmDot').classList.contains('storage_unavailable') && !!_hmTimer")
            page.wait_for_function("!document.getElementById('hmDot').classList.contains('storage_unavailable')", timeout=22000)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()

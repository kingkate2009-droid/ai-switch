"""Login accounts are not API keys. All persistence/upstreams are isolated."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import pytest

from core import browser_checkin as queue, data, checkin_accounts as runner


@pytest.fixture
def vault():
    data.enable_secrets_encryption('test-vault-password')
    yield
    data.lock_secrets()


def vendor():
    return data.add_vendor('Fixture', 'custom', 'https://fixture.test/v1',
                           checkin_url='https://fixture.test/checkin', force_new=True)


def config(url='https://fixture.test/login'):
    return {'url': url, 'username_selector': '#username', 'password_selector': '#password',
            'submit_selector': '#submit', 'identity_selector': '#identity'}


def test_login_accounts_encrypted_crud_and_no_key_migration(vault):
    v = vendor()
    key = data.add_key(v['id'], 'API key', 'fixture-secret')
    data.record_key_checkin(v['id'], key['id'], queue._today(), {'status': 'success'})
    assert data.list_checkin_accounts(v['id']) == []
    a = data.save_checkin_account(v['id'], username='alice', password='pass-alice', login=config())
    b = data.save_checkin_account(v['id'], username='bob', password='pass-bob', login=config())
    assert a['id'] != b['id'] and a['id'] != key['id']
    raw = json.dumps(data._load_sqlite_document())
    from core.crypto_secrets import is_encrypted_secret
    assert 'pass-alice' not in raw and 'pass-bob' not in raw
    assert all(is_encrypted_secret(row['password']) for row in
               data._load_sqlite_document()['vendors'][0]['checkin_accounts'])
    data.save_checkin_account(v['id'], a['id'], username='alice', password='', name='A')
    assert data.get_checkin_account(v['id'], a['id'])['password'] == 'pass-alice'
    with pytest.raises(ValueError, match='account_not_found'):
        data.save_checkin_account(v['id'], 'missing', username='new', password='secret', login=config())
    with pytest.raises(ValueError, match='username already exists'):
        data.save_checkin_account(v['id'], username='ALICE', password='secret', login=config())
    with pytest.raises(ValueError, match='remove check-in'):
        data.disable_secrets_encryption('test-vault-password')
    data.lock_secrets()
    assert not data.get_checkin_account(v['id'], a['id'])['password']
    with pytest.raises(RuntimeError):
        data.save_checkin_account(v['id'], username='eve', password='secret')
    data.unlock_secrets('test-vault-password')
    assert data.get_checkin_account(v['id'], b['id'])['password'] == 'pass-bob'
    assert data.delete_checkin_account(v['id'], a['id'])
    assert data.get_key(v['id'], key['id'])['checkin_log'][queue._today()]['status'] == 'success'


def test_identity_change_and_backup_do_not_leak_or_reuse_results(vault):
    from core.crypto_secrets import is_encrypted_secret
    from app import app
    v = vendor()
    a = data.save_checkin_account(v['id'], username='alice', password='unique-fixture-password', login=config())
    data.record_checkin_account(v['id'], a['id'], queue._today(), {'status': 'done'})
    with app.test_client() as client:
        backup = client.get('/api/backup/export')
        assert backup.status_code == 200
        assert 'unique-fixture-password' not in backup.text
        assert is_encrypted_secret(backup.json['data']['vendors'][0]['checkin_accounts'][0]['password'])
    saved = data.save_profile('fixture-login')
    assert 'unique-fixture-password' not in __import__('pathlib').Path(saved['path']).read_text()
    data.save_checkin_account(v['id'], a['id'], username='new-alice', name='renamed', login=config())
    changed = data.get_checkin_account(v['id'], a['id'])
    assert not changed.get('checkin_last') and changed['checkin_log'] == {}
    data.lock_secrets()
    assert not data.get_checkin_account(v['id'], a['id'])['password']
    assert app.test_client().delete(f"/api/vendors/{v['id']}/checkin-accounts/{a['id']}").status_code == 423


def test_extension_cannot_spoof_isolated_account_result(vault, monkeypatch):
    from app import app
    monkeypatch.setattr(runner, 'launch', lambda ident: None)
    v = vendor()
    a = data.save_checkin_account(v['id'], username='alice', password='pass-alice', login=config())
    job = queue.start(v['id'], account_id=a['id'])
    # Use the registered endpoint, not a fabricated credential transport.
    rule = next(rule for rule in app.url_map.iter_rules() if rule.endpoint == 'api_browser_checkin_extension_update')
    result = app.test_client().post(str(rule).replace('<ident>', job['id']), json={'status': 'done'})
    assert result.status_code == 409
    assert not data.get_checkin_account(v['id'], a['id']).get('checkin_last')


def test_backup_roundtrip_merge_and_reenable_preserve_credentials(vault):
    import copy
    from core.crypto_backup import maybe_decrypt
    v = vendor()
    a = data.save_checkin_account(v['id'], username='alice', password='pass-alice', login=config())
    backup = data.export_backup()
    data.delete_checkin_account(v['id'], a['id'])
    data.import_backup(backup, mode='merge')
    assert data.get_checkin_account(v['id'], a['id'])['password'] == 'pass-alice'
    data.import_backup(backup, mode='replace')
    assert data.get_checkin_account(v['id'], a['id'])['password'] == 'pass-alice'
    encrypted = data.export_backup(password='outer-backup-password')
    assert 'pass-alice' not in json.dumps(encrypted)
    assert maybe_decrypt(encrypted, 'outer-backup-password')['data']['vendors'][0]['checkin_accounts']
    data.lock_secrets()
    data.enable_secrets_encryption('test-vault-password')
    assert data.get_checkin_account(v['id'], a['id'])['password'] == 'pass-alice'
    with pytest.raises(ValueError, match='wrong password'):
        data.enable_secrets_encryption('different-password')
    assert data.get_checkin_account(v['id'], a['id'])['password'] == 'pass-alice'
    foreign = copy.deepcopy(backup)
    foreign['data']['settings']['secrets_kdf']['salt'] = 'foreign'
    with pytest.raises(ValueError, match='matching secrets vault'):
        data.import_backup(foreign)
    assert data.get_checkin_account(v['id'], a['id'])['password'] == 'pass-alice'


def test_lock_during_job_keeps_terminal_result_without_history_write(vault):
    v = vendor()
    a = data.save_checkin_account(v['id'], username='alice', password='pass-alice', login=config())
    job = queue.start(v['id'], account_id=a['id'])
    data.lock_secrets()
    result = queue.extension_update(job['id'], {'status': 'failed', 'code': 'account_unavailable'})
    assert result['status'] == 'failed'
    data.unlock_secrets('test-vault-password')
    assert not data.get_checkin_account(v['id'], a['id'])['checkin_log']


def test_supplier_merge_refuses_to_drop_or_guess_login_identities(vault):
    v = vendor()
    data.save_checkin_account(v['id'], username='alice', password='pass-alice', login=config())
    data.add_vendor('Duplicate', 'custom', 'https://fixture.test/v1', force_new=True)
    assert data.merge_duplicate_vendors_by_url(dry_run=True)['groups'] == 1
    with pytest.raises(ValueError, match='migrate login accounts'):
        data.merge_duplicate_vendors_by_url(dry_run=False)
    assert len(data.get_vendors()) == 2
    assert data.list_checkin_accounts(v['id'])[0]['password'] == 'pass-alice'


def test_concurrent_starts_reuse_one_account_job(vault):
    from concurrent.futures import ThreadPoolExecutor
    v = vendor()
    a = data.save_checkin_account(v['id'], username='alice', password='pass-alice', login=config())
    barrier = threading.Barrier(4)
    def start(_):
        barrier.wait(timeout=5)
        return queue.start(v['id'], account_id=a['id'])['id']
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(start, range(4)))
    assert len(set(ids)) == 1
    assert len(queue.jobs()) == 1


def test_cannot_save_hydrated_accounts_under_a_different_vault(vault):
    import copy
    v = vendor()
    data.save_checkin_account(v['id'], username='alice', password='pass-alice', login=config())
    doc = copy.deepcopy(data._load_data())
    doc['settings']['secrets_kdf']['verifier'] = 'different'
    with pytest.raises(RuntimeError, match='vault mismatch'):
        data._save_data(doc)
    data._invalidate_doc_cache()
    assert data.list_checkin_accounts(v['id'])[0]['password'] == 'pass-alice'


def test_account_api_redaction_boundaries_and_jobs(vault, monkeypatch):
    from app import app
    monkeypatch.setattr('app.reconcile_all_async', lambda: None)
    monkeypatch.setattr(runner, 'launch', lambda ident: None)
    c = app.test_client()
    v = vendor()
    path = '/api/vendors/' + v['id']
    result = c.post(path + '/checkin-accounts', json={
        'username': 'alice', 'password': 'never-echo-me', 'login': config()})
    assert result.status_code == 201, result.json
    a = result.json['account']
    for url in (path + '/checkin-accounts', path + '/detail', '/api/vendors', '/api/vendors/summary'):
        response = c.get(url)
        assert response.status_code == 200
        assert 'never-echo-me' not in response.text and '"password"' not in response.text
    job = c.post(path + '/checkin-browser', json={'account_id': a['id']})
    assert job.status_code == 202, job.json
    assert queue.extension_next(['https://fixture.test/*'])['task'] is None
    assert 'never-echo-me' not in json.dumps(queue.jobs())
    assert c.delete(path + '/checkin-accounts/' + a['id']).status_code == 409
    queue.extension_update(job.json['id'], {'status': 'done', 'code': 'verified_today'})
    saved = data.get_vendor(v['id'])
    assert saved.get('checkin_last') is None
    assert data.get_checkin_account(v['id'], a['id'])['checkin_last'] == queue._today()
    assert c.post(path + '/checkin-browser', json={'account_id': a['id']}).json['error'] == 'already_checked_in'
    data.lock_secrets()
    assert c.post(path + '/checkin-accounts', json={'username': 'bob', 'password': 'x'}).status_code == 423


def test_key_results_never_block_supplier_login_or_other_account(vault):
    v = vendor()
    key = data.add_key(v['id'], 'legacy', 'legacy-key')
    data.record_key_checkin(v['id'], key['id'], queue._today(), {'status': 'success'})
    a = data.save_checkin_account(v['id'], username='alice', password='pass-alice', login=config())
    b = data.save_checkin_account(v['id'], username='bob', password='pass-bob', login=config())
    assert not queue._already_checked_in(data.get_vendor(v['id']))
    ja = queue.start(v['id'], account_id=a['id'])
    jb = queue.start(v['id'], account_id=b['id'])
    assert ja['id'] != jb['id']
    queue.extension_update(ja['id'], {'status': 'done'})
    assert queue.get_job(jb['id'])['status'] == 'queued'
    assert not data.get_checkin_account(v['id'], b['id']).get('checkin_last')
    assert not data.get_vendor(v['id']).get('checkin_last')


@pytest.mark.parametrize('url', ['https://evil.test/login', 'http://fixture.test/login', 'javascript:alert(1)'])
def test_login_origin_must_be_explicit_and_same(url):
    with pytest.raises(ValueError):
        runner.validate_login_config(config(url), {'checkin_url': 'https://fixture.test/checkin'})


@pytest.mark.parametrize('scenario', ['success', 'wrong-identity', 'captcha', 'cancel', 'lock', 'redirect'])
def test_two_real_local_browser_sessions_have_separate_cookies_and_results(vault, monkeypatch, scenario):
    pytest.importorskip('playwright.sync_api')
    from playwright.sync_api import sync_playwright
    from test_browser_checkin import _chrome
    with sync_playwright() as pw:
        browser = _chrome(pw)
        browser.close()
    logins, claims = [], []
    reported = []
    original_update = queue.extension_update
    def observe(ident, payload):
        reported.append(payload['status'])
        return original_update(ident, payload)
    monkeypatch.setattr(queue, 'extension_update', observe)
    class Site(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            cookie = self.headers.get('Cookie', '')
            user = cookie.removeprefix('user=') if cookie.startswith('user=') else ''
            if self.path == '/login':
                logins.append(cookie)
                body = '<form method="post"><input id="username" name="u"><input id="password" type="password" name="p"><button id="submit">Login</button></form>'
            else:
                if scenario == 'cancel':
                    queue.cancel(next(j['id'] for j in queue.jobs() if j['status'] in queue.ACTIVE))
                elif scenario == 'lock':
                    data.lock_secrets()
                if scenario == 'wrong-identity':
                    user = 'different-user'
                body = '<p id="identity">' + user + '</p><button id="claim" onclick="fetch(\'/claim\',{method:\'POST\'}).then(()=>{this.disabled=true;this.textContent=\'已签到\'})">签到</button>'
                if scenario == 'captcha':
                    body += '<section role="dialog">人机验证，请人工完成<button onclick="fetch(\'/claim\',{method:\'POST\'})">点击验证</button></section>'
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(body.encode())

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get('Content-Length') or '0'))
            if self.path == '/login':
                fields = parse_qs(body.decode())
                assert fields['p'][0] == 'pass-' + fields['u'][0]
                self.send_response(307 if scenario == 'redirect' else 303)
                self.send_header('Set-Cookie', 'user=' + fields['u'][0] + '; Path=/; HttpOnly; SameSite=Strict')
                self.send_header('Location', f'http://localhost:{server.server_port}/claim' if scenario == 'redirect' else '/checkin')
            else:
                claims.append(self.headers.get('Cookie'))
                self.send_response(200)
            self.end_headers()
    server = ThreadingHTTPServer(('127.0.0.1', 0), Site)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        origin = 'http://127.0.0.1:' + str(server.server_port)
        v = data.add_vendor('Local fixture', 'custom', origin, checkin_url=origin + '/checkin', force_new=True)
        for user in (('alice', 'bob') if scenario == 'success' else ('alice',)):
            a = data.save_checkin_account(v['id'], username=user, password='pass-' + user,
                                           login=config(origin + '/login'))
            job = queue.start(v['id'], account_id=a['id'])
            runner.run(job['id'], headless=True, timeout=20 if scenario == 'success' else 4)
            expected = {'success': 'success', 'wrong-identity': 'unverified', 'captcha': 'unverified',
                        'cancel': 'cancelled', 'lock': 'failed', 'redirect': 'failed'}[scenario]
            assert queue.get_job(job['id'])['status'] == expected, queue.get_job(job['id'])
            if scenario == 'success':
                assert data.get_checkin_account(v['id'], a['id'])['checkin_last'] == queue._today()
            else:
                assert not data.get_checkin_account(v['id'], a['id']).get('checkin_last')
        assert logins == (['', ''] if scenario == 'success' else [''])
        assert claims == (['user=alice', 'user=bob'] if scenario == 'success' else [])
        if scenario == 'captcha':
            assert 'needs_captcha' in reported
        assert not data.get_vendor(v['id']).get('checkin_last')
    finally:
        server.shutdown()
        thread.join(timeout=2)

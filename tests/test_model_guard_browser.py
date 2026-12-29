"""Read a legacy report and review a real incident in an isolated local UI."""
import threading
from urllib.parse import urlsplit

import pytest
from werkzeug.serving import make_server

import app as web
from core import model_guard as guard, model_quality as quality


def test_quality_fingerprint_and_release(monkeypatch):
    playwright = pytest.importorskip('playwright.sync_api')
    model = 'GPT-6.3-astra'
    sample = {'status': 'passed', 'response_model': 'GPT-6-luna', 'fingerprint': {'system_fingerprint': 'fp-demo'}}
    record = {'status': 'completed', 'profile': 'quick', 'total': 12, 'results': [sample] * 9 +
              [dict(sample, response_model=model)] * 3, 'endpoint': 'openai_chat'}
    vendor = {'id': 'demo', 'name': 'Fixture', 'keys': [{'id': 'k', 'models': [model], 'quality_scores': {model: record}}]}
    monkeypatch.setattr(quality, 'get_vendors', lambda: [vendor])
    monkeypatch.setattr(web, 'get_vendor', lambda _: vendor)
    with pytest.raises(guard.Blocked):
        guard.quarantine('demo', 'k', model, 'gateway', 'system_tamper')
    server = make_server('127.0.0.1', 0, web.app, threaded=True)
    origin = f'http://127.0.0.1:{server.server_port}'
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    writes, errors = [], []

    def local(route):
        req = route.request
        path = urlsplit(req.url).path
        if not req.url.startswith(origin + '/'):
            return route.abort()
        if req.method != 'GET':
            if path != '/api/models/guard/release':
                return route.abort()
            writes.append(path)
        if not path.startswith('/api/') or path.startswith('/api/models/') or path.endswith('/quality'):
            return route.continue_()
        route.fulfill(json={'onboarding_done': True} if path == '/api/settings' else {})

    try:
        with playwright.sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel='chrome', headless=True)
            except playwright.Error:
                pytest.skip('Chrome unavailable')
            page = browser.new_page(locale='zh-CN', service_workers='block')
            page.route('**/*', local)
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.on('dialog', lambda d: d.accept())
            page.add_init_script("localStorage.setItem('aiswitch_onboarding_skip','1')")
            page.set_default_timeout(6000)
            page.goto(origin + '/#quality')
            page.locator('.quality-vendor-row').click()
            page.locator('.quality-model-row').get_by_text('已封禁').wait_for()
            page.locator('#qualityInspectionBody .quality-report summary').first.click()
            page.locator('#qualityInspectionBody').get_by_text('GPT-6-luna 75% (9)', exact=False).first.wait_for()
            page.locator('#qualityInspectionBody .quality-report button').click()
            page.locator('.quality-sample').first.wait_for()
            assert 'GPT-6-luna 75% (9)' in page.locator('#qualityInspectionBody').inner_text()
            assert 'identity_evidence' not in record
            page.locator('#modelGuardStatus button').click()
            page.get_by_text('当前没有封禁的模型').wait_for()
            page.locator('.quality-model-row button').wait_for()
            assert not guard.blocked('demo', model) and len(writes) == 1 and not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)

import json

import pytest

from core import gateway as gw
from test_gateway import inventory, run, group, Upstream


def setup_policy(monkeypatch, cap=0.006):
    saved = group()
    saved.update(strategy='intent', intent_usd=cap, mask_contacts=True)
    saved['members'][1]['intent'] = 'code'
    monkeypatch.setattr(gw, '_context_limit', lambda m: 1000)
    monkeypatch.setattr(gw.budget, 'get_model_price', lambda model: dict(known=True, input=1, output=2))
    return gw.save_group(saved, saved['id'])


@pytest.mark.parametrize('text,intent,first,reason', [
    ('写代码', 'code', 'beta', 'intentMatch'), ('hello', 'general', 'alpha', 'intentMatch'),
    ('Translate this code', 'translate', 'alpha', 'intentDefault'), ('总结一下', 'summary', 'alpha', 'intentDefault')])
def test_intent_uses_latest_turn_and_explains_order(inventory, monkeypatch, text, intent, first, reason):
    setup_policy(monkeypatch)
    body = dict(model='coding-main', messages=[{'role':'user','content':'translate'},
                                                {'role':'user','content':text + ' person@example.org'}])
    sent = []
    r = run(inventory[0], lambda m, p, *a: sent.append(p) or Upstream(), body=body)
    assert r.status_code == 200 and len(sent) == 1 and sent[0]['model'] == first
    choice = gw.traces()[0]['selection']
    assert (choice['intent'], choice['reason'], choice['reserved_micro_usd']) == (intent, reason, 3000)
    assert 'person@example.org' not in json.dumps([sent, gw.traces()])


def test_intent_limit_spans_fallback_and_unknown_prices(inventory, monkeypatch):
    setup_policy(monkeypatch, cap=0.005999)
    sent = []
    def send(m, *args):
        sent.append(m['model'])
        return Upstream(429)
    assert run(inventory[0], send).status_code == 422
    assert gw.traces()[0]['error_class'] == 'intent_cost_limit' and sent == ['alpha']
    monkeypatch.setattr(gw.budget, 'get_model_price', lambda model: dict(known=False))
    assert run(inventory[0], send).status_code == 422
    assert gw.traces()[0]['error_class'] == 'intent_cost_unknown' and sent == ['alpha']


def test_intent_exact_limit_and_original_daily_budget(inventory, monkeypatch):
    saved = setup_policy(monkeypatch)
    saved['daily_budget'] = {'requests': 1}
    gw.save_group(saved, saved['id'])
    responses = iter([Upstream(429), Upstream()])
    assert run(inventory[0], lambda *a: next(responses)).status_code == 200
    assert gw.traces()[0]['selection']['reserved_micro_usd'] == 6000
    assert run(inventory[0], lambda *a: pytest.fail('daily cap')).status_code == 429


def test_intent_rejects_invalid_policies(inventory):
    saved = group()
    for cap in (None, True, -1, float('nan'), 0.0000001):
        with pytest.raises(ValueError):
            gw.save_group(dict(saved, strategy='intent', intent_usd=cap), saved['id'])
    with pytest.raises(ValueError):
        gw.save_group(dict(saved, strategy='intent', intent_usd=1, allow_fusion=True), saved['id'])


def test_gateway_intent_privacy_editor(inventory):
    import threading
    from app import app
    from werkzeug.serving import make_server
    playwright = pytest.importorskip('playwright.sync_api')
    saved = group()
    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with playwright.sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel='chrome', headless=True)
            except playwright.Error:
                pytest.skip('Chrome unavailable')
            page = browser.new_page(locale='zh-CN')
            origin = f'http://127.0.0.1:{server.server_port}'
            page.set_default_timeout(10000)
            page.add_init_script("localStorage.setItem('aiswitch_onboarding_skip','1')")
            page.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin + '/') else r.abort())
            page.goto(origin)
            page.evaluate("switchView('routes')")
            page.locator('#smartGateway .profile-actions button').first.click()
            page.locator('#gwEditor select:has(option[value=intent])').select_option('intent')
            page.locator('#gwEditor .gw-fields input[step]').fill('0.006')
            page.locator('#gwEditor .gw-fields input[type=checkbox]').nth(2).check()
            page.locator('#gwMembers select').last.select_option('code')
            with page.expect_response(origin+'/api/gateway/groups/'+saved['id']) as response:
                page.locator('#gwEditor button[type=submit]').click()
            assert response.value.status == 200
            row = gw.groups()[0]
            assert row['intent_usd'] == 0.006 and row['mask_contacts'] and row['members'][1]['intent'] == 'code'
            from core import gateway_plugins
            page.on('dialog', lambda dialog: dialog.accept())
            page.wait_for_function('gatewayDraft === null && gatewayState.groups[0].mask_contacts')
            page.locator('#gwPackages summary').click()
            panel = page.locator('#gwPackages')
            manifest = dict(name='local', version='1.0.0', permissions=['chat.default.top_p'], defaults={'top_p':0.7})
            panel.locator('textarea').fill(json.dumps(manifest))
            panel.locator('input').fill('{"temperature":0}')
            panel.get_by_role('button', name='本地试运行', exact=False).click()
            panel.locator('#gwPluginPreview').get_by_text('"top_p":0.7', exact=False).wait_for(timeout=5000)
            assert '"temperature":0' in panel.locator('#gwPluginPreview').inner_text()
            assert not gateway_plugins.catalog()['packages']
            panel.locator('button').first.click()
            panel.locator('p select').wait_for()
            panel.locator('p button').first.click()
            page.wait_for_function("document.querySelector('#gwPackages p select').parentNode.firstChild.textContent.includes('local@1.0.0')")
            assert gateway_plugins.catalog()['bindings'][row['id']][0]['id'] == 'local@1.0.0'
            gw.record_trace({'at':'2026-12-15T00:00:00Z','requested_model':'published','status':'success',
                             'plugin':{'id':'local@1.0.0','fields':['top_p']},'attempts':[{'internal':'private'}]})
            page.locator('.nav-item[data-view=plugins]').click()
            center = page.locator('#centerPackages')
            center.locator('p select').wait_for()
            assert 'local@1.0.0' in center.inner_text()
            usage = page.locator('#pluginUsage').inner_text()
            assert 'published' in usage and 'top_p' in usage and 'private' not in usage
            center.locator('textarea').fill(json.dumps(manifest))
            center.get_by_role('button', name='本地试运行', exact=False).click()
            page.locator('#centerPreview').get_by_text('"top_p":0.7', exact=False).wait_for()
            center.locator('p button').nth(1).click()
            page.wait_for_function("!document.querySelector('#centerPackages p select')?.parentNode.firstChild.textContent.includes('local@1.0.0')")
            assert gateway_plugins.catalog()['bindings'][row['id']][0] is None
            center.locator('p button').last.click()
            page.wait_for_function("document.querySelector('#centerPackages p select')?.parentNode.firstChild.textContent.includes('local@1.0.0')")
            assert gateway_plugins.catalog()['bindings'][row['id']][0]['id'] == 'local@1.0.0'
            browser.close()
    finally:
        server.shutdown()
        server.server_close()

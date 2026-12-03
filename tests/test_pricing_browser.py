import threading

import pytest
from werkzeug.serving import make_server

from app import app
from core import pricing


def test_pricing_table_edits_imports_and_saves_in_real_browser(monkeypatch):
    try:
        from playwright.sync_api import Error, expect, sync_playwright
    except ImportError:
        pytest.skip('Playwright is not installed')
    catalog = pricing.get_builtin_pricing()
    monkeypatch.setitem(app.config, 'TESTING', True)
    server = make_server('127.0.0.1', 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel='chrome', headless=True)
            except Error as exc:
                pytest.skip('Local Chrome is unavailable: ' + type(exc).__name__)
            page = browser.new_page(locale='zh-CN')
            page.add_init_script("localStorage.setItem('aiswitch_onboarding_skip','1'); localStorage.setItem('aiswitch_view','dashboard');")
            page.goto(f'http://127.0.0.1:{server.server_port}/', wait_until='domcontentloaded')
            page.locator('.nav-item[data-view="settings"]').click()
            page.locator('#pricingModelRows tr').first.wait_for(timeout=10000)
            assert page.locator('#pricingModelRows tr').count() == len(catalog)
            row = page.locator('#pricingModelRows tr[data-model="gpt-5.2"]')
            assert row.locator('a').get_attribute('href').startswith('https://developers.openai.com/')
            inp = row.locator('input[data-rate="input"]')
            inp.fill('0.75')
            # Draft edits synchronize with JSON but do not affect estimates until saved.
            assert pricing.get_model_price('gpt-5.2')['input'] == 1.75
            assert page.evaluate("JSON.parse(document.querySelector('#setPricingJson').value)['gpt-5.2'].input") == 0.75
            def save():
                with page.expect_response(lambda r: r.url.endswith('/api/settings') and r.request.method == 'POST') as posted:
                    with page.expect_response(lambda r: r.url.endswith('/api/pricing')) as reloaded:
                        page.locator('#settingsSaveBtn').click()
                assert posted.value.ok
                assert reloaded.value.ok

            save()
            assert pricing.get_model_price('gpt-5.2')['input'] == 0.75
            page.locator('#pricingFilter').fill('gpt-5.2')
            expect(row.locator('button')).to_be_visible()
            row.locator('button').click()
            expect(inp).to_have_value('1.75')
            save()
            assert pricing.get_model_price('gpt-5.2')['input'] == 1.75

            page.locator('#pricingJsonEditor summary').click()
            field = page.locator('#setPricingJson')
            field.fill('{"sample/provider-x":{"input":0.25,"output":1.75}}')
            page.locator('#pricingFilter').fill('sample/provider-x')
            custom = page.locator('#pricingModelRows tr[data-model="sample/provider-x"]')
            expect(custom.locator('input[data-rate="output"]')).to_have_value('1.75')
            custom.locator('button').click()
            expect(custom).to_have_count(0)
            page.locator('#pricingImport').set_input_files({
                'name': 'prices.json', 'mimeType': 'application/json',
                'buffer': b'{"sample/provider-x":[0.25,1.75]}',
            })
            expect(custom.locator('input[data-rate="output"]')).to_have_value('1.75')
            save()
            assert pricing.estimate_cost('sample/provider-x', 1_000_000, 1_000_000) == 2.0

            page.once('dialog', lambda dialog: dialog.accept())
            page.locator('#pricingJsonEditor button').click()
            assert page.evaluate("Object.keys(JSON.parse(document.querySelector('#setPricingJson').value)).length") == len(catalog)
            browser.close()
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

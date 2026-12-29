"""APIVS quick-check-in button rendered after hydration; fixture only."""
from pathlib import Path

import pytest

from test_browser_checkin import _chrome


def test_apivs_delayed_quick_checkin_button_is_found_once():
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    script = Path(__file__).resolve().parents[1] / 'browser-extension/site.js'
    with sync_playwright() as p:
        browser = _chrome(p)
        try:
            context = browser.new_context()
            requests = []

            def route_request(route):
                requests.append(route.request.url)
                if route.request.url == 'https://fixture.test/benefits':
                    route.fulfill(content_type='text/html; charset=utf-8', body='''
                        <!doctype html><html><head><meta charset="utf-8"></head>
                        <body><main id="app"></main></body></html>''')
                else:
                    route.abort()

            context.route('**/*', route_request)
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto('https://fixture.test/benefits')
            page.clock.install()
            page.evaluate('''() => {
                window.__reports = [];
                window.__clicks = 0;
                window.chrome = {runtime: {
                    onMessage: {addListener(fn) { window.__listener = fn; }},
                    async sendMessage(message) {
                        window.__reports.push(message);
                        return message.type === 'AI_SWITCH_CLICKED' ? {ok: true} : undefined;
                    }
                }};
                // Mimic the client-rendered APIVS action appearing after initial
                // page settlement, without loading or calling the live service.
                setTimeout(() => {
                    const button = document.createElement('button');
                    button.type = 'button';
                    button.textContent = '快速签到';
                    button.onclick = () => {
                        window.__clicks++;
                        button.disabled = true;
                        button.textContent = '今天已签到';
                    };
                    document.querySelector('#app').append(button);
                }, 6500);
            }''')
            page.add_script_tag(path=str(script))
            page.evaluate("window.__listener({type:'AI_SWITCH_CHECKIN',id:'apivs-fixture'})")
            page.clock.run_for(12_000)

            report = page.evaluate('({clicks:window.__clicks,reports:window.__reports})')
            results = [row['result'] for row in report['reports'] if row['type'] == 'AI_SWITCH_RESULT']
            latches = [row for row in report['reports'] if row['type'] == 'AI_SWITCH_CLICKED']
            assert report['clicks'] == 1, report
            assert len(latches) == 1 and latches[0]['candidateKey'].startswith('label:快速签到'), report
            assert results[-1] == {'status': 'success', 'code': 'verified_today', 'clicked': True}, report
            assert errors == []
            assert requests == ['https://fixture.test/benefits']
        finally:
            browser.close()

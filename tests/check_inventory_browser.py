"""PERF-01 isolated inventory-scale browser workflow. --baseline skips new UI assertions."""
import isolation  # before application imports
import json
import logging
import sys
import threading
from statistics import median
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server
from app import app
from core import data
from core.model_quality import quality_request_settings
from core.quality_regression import evaluation_snapshot
from test_quality_regression import MISSES, _record


def seed():
    vendors = []
    for i in range(654):
        models = [f'model-{j:02}' for j in range(12)]
        key = dict(id='1', name=f'Key {i}', api_key=f'fixture-only-{i}', models=models,
                   model_health={m: dict(healthy=True, checked_at='2026-11-19', message='Fixture endpoint check') for m in models},
                   quality_scores={m: dict(status='completed', score=80, correct=8, total=10, profile='quick',
                        history=[dict(score=75, status='completed', checked_at='2026-11-18') for _ in range(4)]) for m in models[:6]})
        if i == 653:
            key['model_aliases'] = {'model-02': 'Display only'}
            key['endpoint_capabilities'] = {'model-03': {'mode': 'manual', 'selected': []}}
        vendors.append(dict(id=str(i+1), name=f'Fixture {i:03}', provider='custom', api_url='http://127.0.0.1:1',
                            tags=['even' if i%2==0 else 'odd'], keys=[key]))
    data._save_data(dict(vendors=vendors, settings={'health_check_enabled': False}, backends={}))
    data._save_usage_raw([
        {'vendor_id': '18', 'source': 'proxy', 'timestamp': '2026-12-12T01:00:00Z'},
        {'vendor_id': '18', 'source': 'opencode', 'timestamp': '2026-12-12T02:00:00Z'},
        {'vendor_id': '19', 'source': 'proxy', 'timestamp': '2026-12-12T03:00:00Z'},
        {'vendor_id': '20', 'source': 'health.scheduled'},
    ])


def seed_regression():
    # The directory chooses Key 017 for this model; the alert must instead
    # navigate to the secondary Key, whose latest saved suite is Community.
    vendor_id, model = '18', 'model-01'
    key_id = data.add_key(vendor_id, 'Secondary evidence Key', 'fixture-secondary')['id']
    data.update_key_data(vendor_id, key_id, models=[model])
    snapshot = evaluation_snapshot(data.get_vendor(vendor_id), data.get_key(vendor_id, key_id), model)
    for at, profile, failed, score in ((1, 'quick', (), 100), (3, 'quick', (), 100),
                                       (5, 'quick', MISSES, 83.3), (7, 'quick', MISSES, 83.3),
                                       (9, 'community', (), 100)):
        record = _record(at=at, profile=profile, failed=failed, settings=quality_request_settings('openai_chat'))
        assert data.update_model_quality_score(vendor_id, key_id, model, dict(record, score=score), snapshot)
    return f'/api/vendors/{vendor_id}/keys/{key_id}/models/{model}/quality'


def check_regression(page, report_path):
    assert page.evaluate("async () => { await switchLang('en'); return document.documentElement.lang; }") == 'en'
    alert = page.locator('#qualityRegressionAlerts > details')
    expect(alert).to_have_count(1)
    title = alert.locator('summary')
    expect(title).to_contain_text('Confirmed regression')
    expect(title).to_contain_text('Fixture 017 / Secondary evidence Key · Key ID: 2 / model-01')
    title.click()
    expect(alert).to_contain_text('Baseline score: 100/100')
    for second in (1, 3, 5, 7):
        expect(alert).to_contain_text(f'2026-12-28T01:00:0{second}+00:00')
    expect(alert).to_contain_text('16.7')
    expect(alert).to_contain_text('Questions missed in both reports · deduction, literal')
    with page.expect_response(lambda r: urlsplit(r.url).path == report_path) as saved:
        alert.get_by_role('button', name='Open saved report').click()
    assert saved.value.status == 200 and saved.value.request.method == 'GET'
    report = alert.locator('.quality-report').first
    expect(report.locator('summary').first).to_contain_text('community')
    expect(report).to_contain_text('2026-12-28T01:00:09+00:00')
    expect(report).to_contain_text('Questions missed in both reports · deduction, literal')


def check_model_copy(page):
    page.evaluate("""() => {
        window.copies = [];
        Object.defineProperty(navigator, 'clipboard', {configurable: true,
            value: {writeText: async text => window.copies.push(text)}});
    }""")
    page.locator('#keysBody .models-link').click()
    modal = page.locator('#modelsModal')
    modal.get_by_role('button', name='model-01', exact=True).click()
    modal.locator('input[type=search]').fill('model-02')
    modal.get_by_role('button', name='model-02', exact=True).press('Enter')
    assert page.evaluate('window.copies') == ['model-01', 'model-02']
    assert modal.is_visible() and modal.locator('input[type=text]').input_value() == 'Display only'
    for n, version in enumerate(('v1', 'v2'), 3):
        modal.locator(f'[data-opencode-version="{version}"]').press('Space')
        page.wait_for_function('n => window.copies.length === n', arg=n)
        entries = json.loads('{' + page.evaluate('window.copies.at(-1)') + '}')
        assert len(entries) == 1
        block = next(iter(entries.values()))
        assert list(block['models']) == ['model-02']
        assert block['models']['model-02']['name'] == 'Display only'
        assert block['options' if version == 'v1' else 'settings']['apiKey'] == 'fixture-only-653'
        assert modal.is_visible() and modal.locator('input[type=search]').input_value() == 'model-02'
    modal.locator('input[type=search]').fill('model-03')
    with page.expect_response(lambda r: '/opencode-config?' in r.url) as failed:
        modal.locator('[data-opencode-version="v1"]').click()
    assert failed.value.status == 400 and page.evaluate('window.copies.length') == 4
    modal.locator('.modal-footer button').click()
    for n, version in enumerate(('v1', 'v2'), 5):
        page.locator('#keysBody tr[data-key-id="1"] .actions-more > button').click()
        page.locator(f'.actions-more-menu.open [data-opencode-version="{version}"]').click()
        page.wait_for_function('n => window.copies.length === n', arg=n)
        entries = json.loads('{' + page.evaluate('window.copies.at(-1)') + '}')
        models = next(iter(entries.values()))['models']
        assert len(models) == 11 and 'model-03' not in models
        assert models['model-02']['id' if version == 'v1' else 'modelID'] == 'model-02'
    assert page.locator('.key-check').first.is_checked()
    page.evaluate('delete navigator.clipboard')


def main():
    baseline = '--baseline' in sys.argv
    seed(); logging.getLogger('werkzeug').setLevel(logging.ERROR)
    report_path = seed_regression() if not baseline else None
    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    def local(route):
        path = urlsplit(route.request.url).path
        if not route.request.url.startswith(origin+'/'):
            return route.abort()
        if (not path.startswith('/api/') or path in ('/api/vendors', '/api/vendors/summary', '/api/models/quality-catalog', '/api/lang')
                 or path.startswith('/api/vendors/') and path.endswith('/detail')
                 or path == report_path and route.request.method == 'GET'
                or path == '/api/vendors/654/keys/1/opencode-config' and route.request.method == 'GET'):
            return route.continue_()
        # No unrelated management tools, balance, ratios, or suppliers in this workflow.
        return route.fulfill(json={'onboarding_done': True} if path=='/api/settings' else {})
    runs=[]
    try:
        with sync_playwright() as p:
            browser=p.chromium.launch(channel='chrome'); errors=[]
            for _ in range(3):
                ctx=browser.new_context(locale='zh-CN'); page=ctx.new_page(); page.route('**/*',local)
                page.on('pageerror',lambda e: errors.append(str(e)))
                page.goto(origin); page.wait_for_function("document.querySelector('#statVendors').textContent === '654'")
                page.wait_for_load_state('networkidle')
                page.evaluate("window.startV=performance.now(); switchView('vendors')")
                page.wait_for_function("document.querySelector('#detailVendorName').textContent==='Fixture 000'")
                ms=page.evaluate('performance.now()-startV'); rows=page.locator('#vendorList .vendor-item').count()
                click=page.evaluate("""async () => {let t=performance.now(); await selectVendor('18');return performance.now()-t}""")
                assert page.locator('#detailVendorName').text_content()=='Fixture 017'
                page.evaluate("switchView('quality')"); page.wait_for_selector('.quality-vendor-row'); page.wait_for_load_state('networkidle')
                resources=page.evaluate("""() => [...performance.getEntriesByType('navigation'),...performance.getEntriesByType('resource')]
                    .filter(r=>new URL(r.name).origin===location.origin).map(r=>[new URL(r.name).pathname,r.encodedBodySize])""")
                hot=[(path,size) for path,size in resources if path in ('/','/api/vendors','/api/vendors/summary','/api/models/quality-catalog') or path.endswith('/detail')]
                runs.append(dict(requests=len(hot), bytes=sum(s for _,s in hot), home=hot[0][1], quality=next(s for path,s in hot if path.endswith('quality-catalog')),
                                 rows=rows, open_ms=round(ms,1), select_ms=round(click,1)))
                if not baseline:
                    assert rows==50 and all(path!='/api/vendors' for path,_ in hot)
                    page.evaluate("switchView('vendors')"); page.wait_for_load_state('networkidle')
                    page.locator('[data-vendor-tab=recent]').click()
                    assert page.locator('#vendorList .vendor-item').count() == 2
                    assert page.locator('#vendorList .vendor-item').first.get_attribute('data-vendor-id') == '18'
                    page.locator('#vendorList .vendor-item').first.click()
                    page.wait_for_function("selectedVendorId==='18' && document.querySelector('#detailVendorName').textContent==='Fixture 017'")
                    assert page.locator('#favoriteVendorBtn').is_visible()
                    page.locator('#favoriteVendorBtn').click()
                    assert page.locator('#favoriteVendorBtn').get_attribute('aria-pressed') == 'true'
                    page.locator('[data-vendor-tab=favorites]').click()
                    assert page.locator('#vendorList .vendor-item').count() == 1
                    page.reload(); page.wait_for_function('_allVendorsData.length===654')
                    page.evaluate("switchView('vendors'); setVendorTab('favorites')")
                    assert page.locator('#vendorList .vendor-item').first.get_attribute('data-vendor-id') == '18'
                    page.locator('#vendorList .vendor-fav-btn').click()
                    assert page.locator('#vendorList .vendor-item').count() == 0
                    page.locator('[data-vendor-tab=all]').click()
                    page.evaluate("selectVendor('18')"); page.wait_for_function("_currentVendor?.id==='18'")
                    page.locator('#vendorPager button').last.click(); assert page.locator('#vendorPager .pager-page').text_content().startswith('2 /')
                    assert page.locator('#detailVendorName').text_content()=='Fixture 017'
                    page.locator('#vendorSearch').fill('Fixture 65'); assert page.locator('#vendorList .vendor-item').count()==5
                    page.locator('#vendorList .vendor-item').last.click(); page.wait_for_function("_currentVendor?.name==='Fixture 653'")
                    page.locator('#keySearch').fill('Key 653'); page.locator('.key-check').first.check()
                    await_reload="async () => { await loadVendors(); return [_currentVendor.name,$('keySearch').value,document.querySelector('.key-check').checked]; }"
                    assert page.evaluate(await_reload)==['Fixture 653','Key 653',True]
                    assert page.locator('#vendorSearch').input_value()=='Fixture 65'
                    if len(runs) == 1:
                        check_model_copy(page)
                    page.locator('#vendorSearch').fill(''); page.evaluate("setTagFilter('odd')"); assert page.locator('#vendorList .vendor-item').count()==50
                    page.evaluate("switchView('quality')"); page.wait_for_load_state('networkidle')
                    page.locator('#qualityInspectionSearch').fill('Fixture 653')
                    expect(page.locator('.quality-vendor-row')).to_have_count(1)
                    page.locator('.quality-vendor-row').first.click(); assert page.locator('.quality-model-row').count()==12
                    if len(runs) == 1:
                        check_regression(page, report_path)
                        assert page.locator('#qualityProfile').input_value() == 'standard'
                        assert page.evaluate('qualitySampleCount(qualitySettings())') == 44
                        page.locator('#qualityProfile').select_option('center')
                        choices = page.locator('#qualityQuestionList input')
                        assert choices.count() == 52
                        choices.first.check()
                        choices.last.check()
                        page.locator('#qualityRepeats').select_option('2')
                        assert page.evaluate('qualitySampleCount(qualitySettings())') == 4
                        assert len(page.evaluate('qualitySettings().case_ids')) == 2
                        page.evaluate('pickQuestions(false)')
                        assert page.evaluate('qualitySettings().case_ids') == []
                        page.locator('#qualityProfile').select_option('standard')
                        page.locator('#qualityRepeats').select_option('1')
                    assert page.evaluate("async () => { await switchLang('zh-TW'); return document.documentElement.lang; }")=='zh-TW'
                ctx.close()
            browser.close(); assert not errors,errors
    finally:
        server.shutdown(); server.server_close()
    print(json.dumps({'runs':runs,'median':{k:median(r[k] for r in runs) for k in runs[0]}},indent=2))


if __name__=='__main__': main()

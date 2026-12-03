"""PERF-01 isolated inventory-scale browser workflow. --baseline skips new UI assertions."""
import isolation  # before application imports
import json
import logging
import sys
import threading
from statistics import median
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server
from app import app
from core import data


def seed():
    vendors = []
    for i in range(654):
        models = [f'model-{j:02}' for j in range(12)]
        key = dict(id='1', name=f'Key {i}', api_key=f'fixture-only-{i}', models=models,
                   model_health={m: dict(healthy=True, checked_at='2026-11-19', message='Fixture endpoint check') for m in models},
                   quality_scores={m: dict(status='completed', score=80, correct=8, total=10, profile='quick',
                       history=[dict(score=75, status='completed', checked_at='2026-11-18') for _ in range(4)]) for m in models[:6]})
        vendors.append(dict(id=str(i+1), name=f'Fixture {i:03}', provider='custom', api_url='http://127.0.0.1:1',
                            tags=['even' if i%2==0 else 'odd'], keys=[key]))
    data._save_data(dict(vendors=vendors, settings={'health_check_enabled': False}, backends={}))


def main():
    baseline = '--baseline' in sys.argv
    seed(); logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    def local(route):
        path = urlsplit(route.request.url).path
        if not route.request.url.startswith(origin+'/'):
            return route.abort()
        if (not path.startswith('/api/') or path in ('/api/vendors', '/api/vendors/summary', '/api/models/quality-catalog', '/api/lang')
                or path.startswith('/api/vendors/') and path.endswith('/detail')):
            return route.continue_()
        # No unrelated management tools, balance, ratios, or suppliers in this workflow.
        return route.fulfill(json={'onboarding_done': True} if path=='/api/settings' else {})
    runs=[]
    try:
        with sync_playwright() as p:
            browser=p.chromium.launch(channel='chrome'); errors=[]
            for _ in range(3):
                ctx=browser.new_context(); page=ctx.new_page(); page.route('**/*',local)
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
                    page.locator('#vendorPager button').last.click(); assert page.locator('#vendorPager .pager-page').text_content().startswith('2 /')
                    assert page.locator('#detailVendorName').text_content()=='Fixture 017'
                    page.locator('#vendorSearch').fill('Fixture 65'); assert page.locator('#vendorList .vendor-item').count()==5
                    page.locator('#vendorList .vendor-item').last.click(); page.wait_for_function("_currentVendor?.name==='Fixture 653'")
                    page.locator('#keySearch').fill('Key 653'); page.locator('.key-check').first.check()
                    await_reload="async () => { await loadVendors(); return [_currentVendor.name,$('keySearch').value,document.querySelector('.key-check').checked]; }"
                    assert page.evaluate(await_reload)==['Fixture 653','Key 653',True]
                    assert page.locator('#vendorSearch').input_value()=='Fixture 65'
                    page.locator('#vendorSearch').fill(''); page.evaluate("setTagFilter('odd')"); assert page.locator('#vendorList .vendor-item').count()==50
                    page.evaluate("switchView('quality')"); page.wait_for_load_state('networkidle')
                    page.locator('#qualityInspectionSearch').fill('Fixture 653'); assert page.locator('.quality-vendor-row').count()==1
                    page.locator('.quality-vendor-row').first.click(); assert page.locator('.quality-model-row').count()==12
                    assert page.evaluate("async () => { await switchLang('zh-TW'); return document.documentElement.lang; }")=='zh-TW'
                ctx.close()
            browser.close(); assert not errors,errors
    finally:
        server.shutdown(); server.server_close()
    print(json.dumps({'runs':runs,'median':{k:median(r[k] for r in runs) for k in runs[0]}},indent=2))


if __name__=='__main__': main()

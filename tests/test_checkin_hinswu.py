"""Sanitized Hinswu profile card; isolated Chrome, never requests the live site."""
from pathlib import Path

import pytest

from test_browser_checkin import _chrome


# Preserve the significant structure from the reported DOM, not profile details,
# third-party scripts, account IDs, balances, or the site's remote assets.
CARD = '''<div data-slot="card" class="group/card bg-card" id="daily-card">
  <div class="border-b p-4"><div class="flex">
    <button type="button" id="expand" class="flex">
      <span aria-hidden="true"><svg width="20" height="20"></svg></span>
      <div><div><h3>每日签到</h3>
        <div class="badge"><svg width="12" height="12" aria-hidden="true"></svg>已签到</div>
        <span><svg width="16" height="16" aria-hidden="true"></svg></span>
      </div><p>今天 +$1.00</p></div>
    </button>
    <button type="button" data-disabled="" tabindex="0" disabled=""
      data-slot="button" id="claim" class="group/button">已签到</button>
  </div></div>
</div>'''


@pytest.mark.parametrize('scenario', [
    'completed', 'disabled-only', 'late-completed', 'iframe-completed',
    'scroll-container', 'hidden-card', 'yesterday', 'pending-to-done',
])
def test_hinswu_profile_completion_without_duplicate_click(scenario):
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    script = Path(__file__).resolve().parents[1] / 'browser-extension/site.js'
    with sync_playwright() as p:
        browser = _chrome(p)
        try:
            context = browser.new_context()
            requests = []

            def route_request(route):
                requests.append(route.request.url)
                if route.request.url == 'https://fixture.test/profile':
                    route.fulfill(content_type='text/html; charset=utf-8', body='''
                        <html><head><style>
                        .flex {display:flex; gap:12px} .badge {display:inline-flex}
                        button:disabled {pointer-events:none; opacity:.5}
                        </style></head><body></body></html>''')
                else:
                    route.abort()

            context.route('**/*', route_request)
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto('https://fixture.test/profile')
            page.clock.install()
            page.evaluate('''({html, scenario}) => {
                window.__reports=[]; window.__clicks=0;
                window.chrome={runtime:{
                    onMessage:{addListener(fn){window.__listener=fn;}},
                    async sendMessage(message){window.__reports.push(message); return {ok:true};}
                }};
                let doc=document;
                if(scenario==='iframe-completed') {
                    document.body.innerHTML='<iframe id="profile"></iframe>';
                    doc=document.querySelector('iframe').contentDocument;
                }
                doc.body.innerHTML=html;
                const card=doc.querySelector('#daily-card');
                const claim=doc.querySelector('#claim');
                const expand=doc.querySelector('#expand');
                expand.onclick=()=>window.__clicks++;
                claim.onclick=()=>window.__clicks++;
                if(scenario==='disabled-only') expand.remove();
                if(scenario==='scroll-container') {
                    const scroller=doc.createElement('main');
                    scroller.style.cssText='height:100px;overflow:auto';
                    scroller.innerHTML='<div style="height:1600px">设置与偏好</div>';
                    doc.body.append(scroller); scroller.append(card);
                }
                if(scenario==='late-completed') {
                    card.hidden=true;
                    setTimeout(()=>{card.hidden=false;},5800);
                }
                if(['hidden-card','yesterday','pending-to-done'].includes(scenario)) {
                    if(scenario==='hidden-card') card.hidden=true;
                    if(scenario==='yesterday') {
                        expand.remove(); claim.textContent='昨天已签到';
                        card.querySelector('p')?.remove();
                    }
                    if(scenario==='pending-to-done') card.remove();
                    const pending=doc.createElement('button');
                    pending.id='pending'; pending.textContent='立即签到';
                    pending.onclick=()=>{
                        window.__clicks++; pending.disabled=true;
                        pending.textContent='已签到';
                    };
                    doc.body.append(pending);
                }
            }''', {'html': CARD, 'scenario': scenario})
            page.add_script_tag(path=str(script))
            page.evaluate("window.__listener({type:'AI_SWITCH_CHECKIN',id:'hinswu-fixture'})")
            page.clock.run_for(8500)
            report = page.evaluate('({clicks:window.__clicks,reports:window.__reports})')
            results = [r['result'] for r in report['reports'] if r['type'] == 'AI_SWITCH_RESULT']
            latches = [r for r in report['reports'] if r['type'] == 'AI_SWITCH_CLICKED']
            completed = [r for r in results if r['status'] in ('done', 'success')]
            if scenario in ('hidden-card', 'yesterday', 'pending-to-done'):
                assert report['clicks'] == 1 and len(latches) == 1, report
                assert completed == [{'status': 'success', 'code': 'verified_today', 'clicked': True}], report
            else:
                assert report['clicks'] == 0 and latches == [], report
                assert completed == [{'status': 'done', 'code': 'verified_today', 'clicked': False}], report
            assert errors == []
            assert requests == ['https://fixture.test/profile']
        finally:
            browser.close()

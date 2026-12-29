"""OmniAI-style same-origin iframe acceptance; synthetic DOM, no site login."""
from pathlib import Path

import pytest

from test_browser_checkin import _chrome


@pytest.mark.parametrize('scenario', [
    'top-level', 'iframe', 'nested', 'late-frame', 'already-done',
    'legend-only', 'hidden-frame', 'cross-origin', 'login', 'captcha',
    'latch-denied', 'restored-latch', 'src-frame', 'hidden-ancestor',
    'claimed-en', 'reload-frame', 'two-frames',
    'done-control', 'done-input', 'done-icon', 'done-hidden', 'done-history', 'done-after-click',
])
def test_omniai_embedded_claim_and_safe_boundaries(scenario):
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    script = Path(__file__).resolve().parents[1] / 'browser-extension/site.js'
    calendar = '''<p>本月已签到</p><div>已签到</div><div>未签到</div>
        <span>点击已签到日期，查看领取记录</span><div>已连续签到 2 天</div>
        <div id="reward">今日可领取</div>
        <button id="claim"><span>立即签到</span> · 领取 $10</button>
        <p id="message" role="status"></p>'''
    if scenario == 'already-done':
        calendar = calendar.replace('今日可领取', '今日已领取')
    if scenario == 'claimed-en':
        calendar = calendar.replace('今日可领取', 'Claimed today. See you tomorrow')
    if scenario in ('done-control', 'done-icon', 'done-input'):
        replacement = {'done-control': '<button id="claim" disabled>已签到</button>',
                       'done-icon': '<button id="claim" disabled><span>✔</span> 已簽到</button>',
                       'done-input': '<input id="claim" type="button" value="已签到" disabled>'}[scenario]
        calendar = calendar.replace('<button id="claim"><span>立即签到</span> · 领取 $10</button>', replacement)
    if scenario == 'done-hidden':
        calendar += '<section hidden><button disabled>已签到</button></section>'
    if scenario == 'done-history':
        calendar += '<p>昨天已签到</p>'
    if scenario == 'login':
        calendar += '<input type="password">'
    if scenario == 'captcha':
        calendar += '<section role="dialog">人机验证，请人工完成</section>'
    with sync_playwright() as p:
        browser = _chrome(p)
        try:
            context = browser.new_context()
            requests = []

            def route_request(route):
                requests.append(route.request.url)
                if route.request.url == 'https://other.test/checkin/':
                    route.fulfill(content_type='text/html; charset=utf-8', body=calendar)
                elif route.request.url == 'https://fixture.test/checkin/':
                    route.fulfill(content_type='text/html; charset=utf-8', body=calendar + '''<script>
                        document.querySelector('#claim').onclick=()=>{
                            top.__clicks++;
                            document.querySelector('#claim').disabled=true;
                            document.querySelector('#message').textContent='签到成功';
                        };
                    </script>''')
                elif route.request.url.startswith('https://fixture.test/'):
                    route.fulfill(content_type='text/html', body='<html><body></body></html>')
                else:
                    route.abort()

            context.route('**/*', route_request)
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto('https://fixture.test/custom/daily-checkin')
            page.clock.install()
            page.evaluate('''() => {
                window.__reports=[]; window.__clicks=0;
                window.chrome={runtime:{
                    onMessage:{addListener(fn){window.__listener=fn;}},
                    async sendMessage(message){
                        window.__reports.push(message);
                        return {ok:window.__allowLatch};
                    }
                }};
                window.__allowLatch=true;
            }''')
            if scenario == 'src-frame':
                page.evaluate("document.body.innerHTML='<iframe id=\"calendar\" src=\"/checkin/\"></iframe>'")
                page.frame_locator('#calendar').locator('#claim').wait_for()
            elif scenario == 'cross-origin':
                page.evaluate("document.body.innerHTML='<iframe src=\"https://other.test/checkin/\"></iframe>'")
                page.wait_for_function("document.querySelector('iframe').contentWindow !== null")
            elif scenario in ('top-level', 'legend-only'):
                page.evaluate('(html) => document.body.innerHTML=html', calendar)
            else:
                page.evaluate('''({html,scenario}) => {
                    window.addCalendar=()=>{
                        const frame=document.createElement('iframe');
                        frame.id='calendar';
                        if(scenario==='hidden-frame') frame.hidden=true;
                        document.body.append(frame);
                        if(scenario==='hidden-ancestor') {
                            const wrapper=document.createElement('section');
                            wrapper.style.opacity='0';
                            document.body.append(wrapper); wrapper.append(frame);
                        }
                        let doc=frame.contentDocument;
                        if(scenario==='nested') {
                            doc.body.innerHTML='<iframe id="inner"></iframe>';
                            doc=doc.querySelector('iframe').contentDocument;
                        }
                        doc.body.innerHTML=html;
                        doc.querySelector('#claim').onclick=()=>{
                            window.__clicks++;
                            if(scenario==='reload-frame') {
                                frame.remove(); window.addCalendar(); return;
                            }
                             doc.querySelector('#claim').disabled=true;
                             if(scenario==='done-after-click') {
                                 doc.querySelector('#claim').textContent='已签到'; return;
                             }
                            doc.querySelector('#message').textContent='签到成功，已到账 $10 余额。';
                            doc.querySelector('#reward').textContent='今日已领取';
                        };
                    };
                    if(scenario==='late-frame') setTimeout(window.addCalendar,5800);
                    else window.addCalendar();
                    if(scenario==='two-frames') {
                        document.querySelector('#calendar').id='first';
                        window.addCalendar();
                    }
                }''', {'html': calendar, 'scenario': scenario})
            if scenario in ('top-level', 'legend-only'):
                page.evaluate('''() => document.querySelector('#claim').onclick=()=>{
                    window.__clicks++;
                    document.querySelector('#claim').disabled=true;
                    document.querySelector('#message').textContent='签到成功';
                }''')
            if scenario == 'latch-denied':
                page.evaluate('window.__allowLatch=false')
            page.add_script_tag(path=str(script))
            page.evaluate('''scenario => window.__listener({
                type:'AI_SWITCH_CHECKIN',id:'fixture',
                clickedButtons:scenario==='restored-latch'?['frame:id:calendar#0/id:claim#0']:[]
            })''', scenario)
            page.clock.run_for(8500)
            report = page.evaluate('({clicks:window.__clicks,reports:window.__reports})')
            results = [r['result'] for r in report['reports'] if r['type'] == 'AI_SWITCH_RESULT']
            latches = [r for r in report['reports'] if r['type'] == 'AI_SWITCH_CLICKED']
            if scenario in ('top-level', 'iframe', 'nested', 'late-frame', 'legend-only', 'src-frame', 'two-frames', 'done-hidden', 'done-history', 'done-after-click'):
                assert report['clicks'] == 1, report
                assert len(latches) == 1
                assert any(r['status'] == 'success' for r in results), report
            elif scenario in ('already-done', 'claimed-en', 'done-control', 'done-input', 'done-icon'):
                assert report['clicks'] == 0 and latches == []
                assert any(r['status'] == 'done' for r in results), report
            elif scenario == 'reload-frame':
                assert report['clicks'] == 1 and len(latches) == 1, report
                assert not any(r['status'] in ('success', 'done') for r in results)
            else:
                assert report['clicks'] == 0, report
                assert not any(r['status'] in ('success', 'done') for r in results), report
                if scenario == 'latch-denied':
                    assert any(r.get('code') == 'click_latch_failed' for r in results)
                elif scenario in ('login', 'captcha'):
                    assert any(r['status'] == ('needs_login' if scenario == 'login' else 'needs_captcha') for r in results), report
                else:
                    assert latches == []
            assert errors == []
            assert all(url.startswith(('https://fixture.test/', 'https://other.test/')) for url in requests)
        finally:
            browser.close()

import threading
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core import browser_checkin, data


def test_extension_contract_is_narrow_and_uses_optional_site_permissions():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / 'browser-extension'
    manifest = json.loads((root / 'manifest.json').read_text())
    assert manifest['manifest_version'] == 3
    assert manifest['optional_host_permissions'] == ['http://*/*', 'https://*/*']
    assert manifest['host_permissions'] == ['http://127.0.0.1:8787/*', 'http://localhost:8787/*']
    worker = (root / 'worker.js').read_text()
    assert 'chrome.permissions.contains' in worker
    assert 'chrome.tabs.create' in worker
    assert 'windowId: bridgeTab.windowId' in worker
    assert 'chrome.debugger' not in worker
    assert "terminalStatus === 'success' && !outcome.clicked" in worker
    assert 'chrome.permissions.request({origins}' in (root / 'popup.js').read_text()
    assert 'AI_SWITCH_GET_ORIGINS' in (root / 'bridge.js').read_text()


def test_extension_closes_after_persisted_success_done_failure_or_unsupported_page():
    from pathlib import Path
    worker = (Path(__file__).resolve().parents[1] / 'browser-extension' / 'worker.js').read_text()
    acknowledgement = worker.index('saved = acknowledgement?.ok === true;')
    close_decision = worker.index("const unsupported = outcome === 'unverified' && message.result?.code === 'button_timeout';")
    remove_tab = worker.index('await chrome.tabs.remove(task.siteTabId)')
    assert acknowledgement < close_decision < remove_tab
    assert "['success', 'done', 'failed'].includes(outcome)" in worker[close_decision:remove_tab]
    assert "outcome === 'unverified' && message.result?.code === 'button_timeout'" in worker[close_decision:remove_tab]
    open_failure = worker.index("result: {status: 'failed', code: 'page_open_failed'}")
    failure_remove = worker.index('if (saved) await chrome.tabs.remove(siteTabId)', open_failure)
    assert worker.index('saved = acknowledgement?.ok === true;', open_failure) < failure_remove


def test_worker_close_is_gated_by_saved_ack_and_captured_site_tab():
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from pathlib import Path
    worker = Path(__file__).resolve().parents[1] / 'browser-extension' / 'worker.js'
    with sync_playwright() as p:
        browser = _chrome(p)
        page = browser.new_page()
        page.evaluate('''() => {
          window.closedTabs=[]; window.storage={activeTasks:{job:{bridgeTabId:10,siteTabId:77}}};
          window.chrome={
            runtime:{onMessage:{addListener(fn){window.listener=fn;}}},
            storage:{session:{async get(){return structuredClone(window.storage);},async set(value){window.storage=value;}}},
            tabs:{async sendMessage(_tabId,message){
              if(message.type==='AI_SWITCH_UPDATE') return {ok:window.persistAck};
              return {ok:true};
            },async remove(id){window.closedTabs.push(id);},onUpdated:{addListener(){},removeListener(){}},onRemoved:{addListener(){}}},
            permissions:{getAll:async()=>({origins:[]})}
          };
        }''')
        page.add_script_tag(path=str(worker))
        page.evaluate('window.persistAck=true; window.listener({type:"AI_SWITCH_RESULT",id:"job",result:{status:"needs_captcha",code:"captcha_waiting",clicked:true}})')
        page.wait_for_timeout(100)
        assert page.evaluate('window.closedTabs') == []
        assert page.evaluate("Boolean(window.storage.activeTasks.job)")
        page.evaluate('window.persistAck=false; window.listener({type:"AI_SWITCH_RESULT",id:"job",result:{status:"success",clicked:true}})')
        page.wait_for_timeout(100)
        assert page.evaluate('window.closedTabs') == []
        page.evaluate('''() => {
          window.storage={activeTasks:{job:{bridgeTabId:10,siteTabId:77}}};
          window.persistAck=true;
          window.listener({type:'AI_SWITCH_RESULT',id:'job',result:{status:'success',clicked:true}});
        }''')
        page.wait_for_function('window.closedTabs.length===1', timeout=3000)
        assert page.evaluate('window.closedTabs') == [77]
        browser.close()


def test_worker_persists_click_latch_and_rebinds_observer_after_navigation():
    from pathlib import Path
    worker = (Path(__file__).resolve().parents[1] / 'browser-extension' / 'worker.js').read_text()
    latch = worker.index("message?.type === 'AI_SWITCH_CLICKED'")
    assert "task.clickedButtons ||= []" in worker[latch:]
    assert "task.clickedButtons.push(message.candidateKey)" in worker[latch:]
    observer = worker.index("chrome.tabs.onUpdated.addListener(async (tabId, changeInfo)")
    assert 'const persisted = await chrome.storage.session.get(\'activeTasks\')' in worker[observer:]
    assert "{type: 'AI_SWITCH_CHECKIN', id, clickedButtons: task.clickedButtons || []}" in worker[observer:]


def test_custom_vendor_script_executes_in_chrome_mock_page_and_latches_click():
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from pathlib import Path
    worker = Path(__file__).resolve().parents[1] / 'browser-extension' / 'worker.js'
    with sync_playwright() as p:
        browser = _chrome(p)
        context = browser.new_context()
        page = context.new_page()
        page.set_content('<button id="checkin">Check in</button><p id="result"></p>')
        page.evaluate('''() => {
          window.calls=[]; window.persisted={activeTasks:{}};
          window.chrome={
            runtime:{onMessage:{addListener(fn){window.listener=fn;}},async sendMessage(message){
              window.calls.push(message.type);
              if(message.type==='AI_SWITCH_CLICKED'){
                window.persisted.activeTasks[message.id] ||= {bridgeTabId:10,siteTabId:20,clickedButtons:[]};
                window.persisted.activeTasks[message.id].clickedButtons ||= [];
                window.persisted.activeTasks[message.id].clickedButtons.push(message.candidateKey);
                return {ok:true};
              }
              return {ok:true};
            }},
            storage:{session:{async set(v){window.persisted=v;},async get(){return structuredClone(window.persisted);}}},
            permissions:{async contains(){return true;}},
            tabs:{async get(){return {windowId:1};},async create(){return {id:20};},
              onUpdated:{addListener(fn){window.loadListener=fn;},removeListener(){}},
              async update(id){setTimeout(()=>window.loadListener(id,{status:'complete'}),0);return {}},
              async sendMessage(_id,message){window.result=message.result;return {ok:true};},async remove(id){window.removedTab=id;}},
            scripting:{async executeScript(options){
              if(options.func){try{window.scriptResult=await options.func(...options.args);}catch(error){window.executionError=String(error);throw error;}return [{result:window.scriptResult}];}
              return [{}];
            }}
          };
        }''')
        worker_source = worker.read_text().replace(
            "} catch (_) { return {status: 'failed', code: 'script_error', clicked}; }",
            "} catch (error) { return {status: 'failed', code: String(error), clicked}; }",
        )
        page.add_script_tag(content=worker_source)
        page.evaluate('''() => window.listener({type:'AI_SWITCH_RUN',bridgeTabId:10,task:{
          id:'fixture-job',url:'https://example.test/checkin',script:
          "await click('#checkin'); document.querySelector('#result').textContent='Check-in successful'; return {status:'success',code:'verified'};"
        }},null,()=>{})''')
        page.wait_for_function("window.result || window.scriptResult", timeout=5000)
        assert page.evaluate("window.result?.status") == 'success', page.evaluate("({calls:window.calls,result:window.result,script:window.scriptResult,active:window.persisted})")
        assert page.locator('#result').inner_text() == 'Check-in successful'
        assert page.evaluate("window.calls.filter(x=>x==='AI_SWITCH_CLICKED').length") == 1
        assert page.evaluate("window.scriptResult.clicked") is True
        page.wait_for_function("window.removedTab === 20", timeout=3000)
        assert page.evaluate("window.removedTab") == 20
        browser.close()


def test_site_script_clicks_each_matching_checkin_candidate_once():
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / 'browser-extension' / 'site.js'
    html = '''<html><body>
      <button id="daily">每日签到</button><button id="bonus"><span>领取签到奖励</span></button>
      <div id="result"></div><script>
      window.counts={daily:0,bonus:0};
      for(const name of Object.keys(window.counts)) document.querySelector('#'+name).onclick=()=>{
        window.counts[name]++;
        document.querySelector('#result').textContent='签到处理中';
      };
      </script></body></html>'''
    with sync_playwright() as p:
        browser = _chrome(p)
        page = browser.new_page()
        page.set_content(html)
        page.evaluate('''() => {
          window.__reports=[];
          window.chrome={runtime:{
            onMessage:{addListener(fn){window.__listener=fn;}},
            sendMessage(message){
              window.__reports.push(message);
              if(message.type==='AI_SWITCH_CLICKED') return Promise.resolve({ok:true});
            }
          }};
        }''')
        page.add_script_tag(path=str(script))
        page.evaluate("window.__listener({type:'AI_SWITCH_CHECKIN',id:'multi-fixture'})")
        page.wait_for_function("window.__reports.filter(x=>x.type==='AI_SWITCH_CLICKED').length===2", timeout=12000)
        page.evaluate("window.__listener({type:'AI_SWITCH_STOP',id:'multi-fixture'})")
        page.wait_for_function("window.__reports.some(x=>x.result?.status==='cancelled')", timeout=3000)
        assert page.evaluate('window.counts') == {'daily': 1, 'bonus': 1}
        latches = page.evaluate("window.__reports.filter(x=>x.type==='AI_SWITCH_CLICKED').map(x=>x.candidateKey)")
        assert len(set(latches)) == 2
        browser.close()


def test_site_script_can_be_injected_twice_without_global_lexical_collision():
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / 'browser-extension' / 'site.js'
    with sync_playwright() as p:
        browser = _chrome(p)
        page = browser.new_page()
        page.set_content('<html><body><button id="claim">签到</button><p id="result"></p></body></html>')
        page.evaluate('''() => {
          window.__errors=[]; window.onerror=(message)=>window.__errors.push(String(message));
          window.__reports=[]; window.__clicks=0;
          document.querySelector('#claim').onclick=()=>{
            window.__clicks++;
            document.querySelector('#result').textContent='签到成功';
          };
          window.chrome={runtime:{
            onMessage:{addListener(fn){window.__listener=fn;}},
            sendMessage(message){
              window.__reports.push(message);
              if(message.type==='AI_SWITCH_CLICKED') return Promise.resolve({ok:true});
            }
          }};
        }''')
        page.add_script_tag(path=str(script))
        page.add_script_tag(path=str(script))
        page.evaluate("window.__listener({type:'AI_SWITCH_CHECKIN',id:'duplicate-injection'})")
        page.wait_for_function("window.__reports.some(x=>x.result?.status==='success')", timeout=12000)
        assert page.evaluate('window.__errors') == []
        assert page.evaluate('window.__clicks') == 1
        browser.close()


def test_site_script_waits_for_dynamic_checkin_controls_before_clicking():
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / 'browser-extension' / 'site.js'
    with sync_playwright() as p:
        browser = _chrome(p)
        page = browser.new_page()
        page.set_content('<html><body><div id="slot"></div><p id="result">今日已签到</p></body></html>')
        page.evaluate('''() => {
          window.__reports=[]; window.__clicks=[]; window.__phase='settling';
          window.chrome={runtime:{
            onMessage:{addListener(fn){window.__listener=fn;}},
            sendMessage(message){
              window.__reports.push(message);
              if(message.type==='AI_SWITCH_CLICKED') return Promise.resolve({ok:true});
            }
          }};
        }''')
        page.add_script_tag(path=str(script))
        page.evaluate('''() => {
          window.__startedAt=Date.now();
          window.__listener({type:'AI_SWITCH_CHECKIN',id:'slow-page'});
          setTimeout(()=>{
            document.querySelector('#result').textContent='';
            document.querySelector('#slot').innerHTML='<button id="daily">每日签到</button><button id="bonus">领取签到奖励</button>';
            document.querySelectorAll('button').forEach(button=>button.onclick=()=>{
              window.__clicks.push({id:button.id, ms:Date.now()-window.__startedAt});
              if (button.id === 'daily' && !window.__clickedBonus) window.__phase = 'waiting-for-late-control';
              if (button.id === 'bonus') window.__phase = 'clicked-all';
              document.querySelector('#result').textContent='签到成功';
            });
          },1800);
          setTimeout(()=>{
            if (!document.querySelector('#bonus')) {
              const bonus=document.createElement('button'); bonus.id='bonus'; bonus.textContent='领取签到奖励';
              bonus.onclick=()=>{
                window.__clickedBonus=true;
                window.__clicks.push({id:bonus.id, ms:Date.now()-window.__startedAt});
                window.__phase='clicked-all';
                document.querySelector('#result').textContent='签到成功';
              };
              document.querySelector('#slot').appendChild(bonus);
            }
          },6000);
        }''')
        page.wait_for_function("window.__reports.some(x=>x.result?.code==='page_settling')")
        page.wait_for_function("window.__reports.some(x=>x.result?.status==='success')", timeout=12000)
        clicks = page.evaluate('window.__clicks')
        assert [click['id'] for click in clicks] == ['daily', 'bonus']
        assert all(click['ms'] >= 5000 for click in clicks)
        assert page.evaluate('window.__phase') == 'clicked-all'
        browser.close()


@pytest.mark.parametrize('status_html', [
    '<p>今日已签到</p>',
    '<p>Already checked in today</p>',
    '<button disabled><svg aria-hidden="true"></svg>Checked in</button>',
    '<p>Today you have checked in.</p>',
    '<button disabled><svg aria-hidden="true"></svg>今日已签到</button>',
    '<button disabled><svg aria-hidden="true"></svg><span>今日已簽到</span></button>',
    '<button disabled><svg aria-hidden="true"></svg>Already checked in today</button>',
    '<p>今日已领取</p>',
    '<button disabled><svg aria-hidden="true"></svg><span>今日已领取</span></button>',
    '<p>今天已经领取</p>',
    '<p>今日已領取</p>',
])
def test_site_script_marks_already_checked_in_or_claimed_before_clicking_visible_button(status_html):
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / 'browser-extension' / 'site.js'
    with sync_playwright() as p:
        browser = _chrome(p)
        page = browser.new_page()
        page.set_content('<html><body><button id="daily">每日签到</button>' + status_html + '</body></html>')
        page.evaluate('''() => {
          window.__reports=[]; window.__clicks=0;
          document.querySelector('#daily').onclick=()=>window.__clicks++;
          window.chrome={runtime:{
            onMessage:{addListener(fn){window.__listener=fn;}},
            sendMessage(message){window.__reports.push(message);}
          }};
        }''')
        page.add_script_tag(path=str(script))
        page.evaluate("window.__listener({type:'AI_SWITCH_CHECKIN',id:'already-done'})")
        page.wait_for_function("window.__reports.some(x=>x.result?.status==='done' && x.result?.code==='verified_today')", timeout=10000)
        assert page.evaluate('window.__clicks') == 0
        browser.close()


@pytest.mark.parametrize('status_html', [
    '<p>今日领取</p>',
    '<p>今日签到</p>',
    '<p>今日未领取</p>',
    '<p>已领取</p>',
    '<p>昨日已领取</p>',
    '<p hidden>今日已领取</p>',
    '<div style="display:none"><span>今日已领取</span></div>',
])
def test_site_script_claim_text_requires_visible_today_completion(status_html):
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / 'browser-extension' / 'site.js'
    with sync_playwright() as p:
        browser = _chrome(p)
        try:
            page = browser.new_page()
            page.route('**/*', lambda route: route.abort())
            page.set_content('<html><body><button id="daily">每日签到</button><p id="result"></p>'
                             + status_html + '</body></html>')
            page.evaluate('''() => {
              window.__reports=[]; window.__clicks=0;
              document.querySelector('#daily').onclick=()=>{
                window.__clicks++;
                document.querySelector('#daily').disabled=true;
                document.querySelector('#result').textContent='今日已领取';
              };
              window.chrome={runtime:{
                onMessage:{addListener(fn){window.__listener=fn;}},
                sendMessage(message){
                  window.__reports.push(message);
                  if(message.type==='AI_SWITCH_CLICKED') return Promise.resolve({ok:true});
                }
              }};
            }''')
            page.add_script_tag(path=str(script))
            page.evaluate("window.__listener({type:'AI_SWITCH_CHECKIN',id:'claim-after-click'})")
            page.wait_for_function("window.__reports.some(x=>x.result?.status==='success' && x.result?.code==='verified_today')", timeout=12000)
            assert page.evaluate('window.__clicks') == 1
            assert page.evaluate("window.__reports.some(x=>x.result?.status==='done')") is False
            assert page.evaluate("window.__reports.find(x=>x.result?.status==='success').result.clicked") is True
        finally:
            browser.close()


@pytest.mark.parametrize(('first_action', 'needs_retry'), [('确认', True), ('重新检测', False)])
def test_site_script_waits_for_human_check_and_handles_confirm_or_retry(first_action, needs_retry):
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / 'browser-extension' / 'site.js'
    html = f'''<html><body><button id="claim">每日签到</button><div id="result"></div>
      <section id="human" role="dialog" aria-modal="true" hidden>
        <p id="challengeText">人机检测，请点击{first_action}</p><button id="challengeAction">{first_action}</button>
      </section><script>
      window.counts={{claim:0, confirm:0, retry:0}};
      document.querySelector('#claim').onclick=()=>{{
        window.counts.claim++;
        document.querySelector('#human').hidden=false;
      }};
      document.querySelector('#challengeAction').onclick=()=>{{
        window.counts.{ 'confirm' if first_action == '确认' else 'retry' }++;
        if ({str(needs_retry).lower()}) {{
          document.querySelector('#challengeText').textContent='人机检测，请重新检测';
          document.querySelector('#challengeAction').textContent='重新检测';
        }} else {{
          document.querySelector('#human').hidden=true;
          document.querySelector('#result').textContent='签到成功';
        }}
      }};
      if ({str(needs_retry).lower()}) document.querySelector('#challengeAction').onclick=()=>{{
        if(document.querySelector('#challengeAction').textContent==='确认') {{
          window.counts.confirm++;
          document.querySelector('#challengeText').textContent='人机检测，请重新检测';
          document.querySelector('#challengeAction').textContent='重新检测';
        }} else {{
          window.counts.retry++;
          document.querySelector('#human').hidden=true;
          document.querySelector('#result').textContent='签到成功';
        }}
      }};
      </script></body></html>'''
    with sync_playwright() as p:
        browser = _chrome(p)
        page = browser.new_page()
        page.set_content(html)
        page.evaluate('''() => {
          window.__reports=[];
          window.chrome={runtime:{
            onMessage:{addListener(fn){window.__listener=fn;}},
            sendMessage(message){
              window.__reports.push(message);
              if(message.type==='AI_SWITCH_CLICKED') return Promise.resolve({ok:true});
            }
          }};
        }''')
        page.add_script_tag(path=str(script))
        page.evaluate("window.__listener({type:'AI_SWITCH_CHECKIN',id:'captcha-fixture'})")
        page.wait_for_function("window.__reports.some(x=>x.result?.code==='captcha_action_submitted')", timeout=12000)
        assert page.evaluate('window.counts.claim') == 1
        if needs_retry:
            page.wait_for_function("window.counts.retry===1", timeout=12000)
        page.wait_for_function("window.__reports.some(x=>x.result?.status==='success')", timeout=12000)
        assert page.evaluate('window.counts') == ({'claim': 1, 'confirm': 1, 'retry': 1} if needs_retry
                                                 else {'claim': 1, 'confirm': 0, 'retry': 1})
        assert page.evaluate("window.__reports.some(x=>x.result?.code==='verified_message')")
        browser.close()


@pytest.mark.parametrize('closeable', [True, False])
def test_site_script_handles_announcement_before_clicking_checkin(closeable):
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / 'browser-extension' / 'site.js'
    dialog = ('<section role="dialog" aria-modal="true"><h2>网站公告</h2>'
              + ('<button id="close">关闭公告</button>' if closeable else '<p>请阅读公告</p>')
              + '</section>')
    page_html = f'''<html><body>{dialog}<button id="claim">前往签到中心</button>
      <p id="result"></p><script>
      window.claimClicks = 0;
      document.querySelector('#close')?.addEventListener('click', () => document.querySelector('[role=dialog]').remove());
      document.querySelector('#claim').addEventListener('click', () => {{
        window.claimClicks++;
        document.querySelector('#result').textContent = '签到成功';
      }});
      </script></body></html>'''
    with sync_playwright() as p:
        browser = _chrome(p)
        page = browser.new_page()
        page.set_content(page_html)
        page.evaluate('''() => {
          window.__reports = [];
          window.chrome = {runtime: {
            onMessage: {addListener(fn) { window.__listener = fn; }},
            sendMessage(message) {
              window.__reports.push(message);
              if (message.type === 'AI_SWITCH_CLICKED') return Promise.resolve({ok:true});
            }
          }};
        }''')
        page.add_script_tag(path=str(script))
        page.evaluate("window.__listener({type: 'AI_SWITCH_CHECKIN', id: 'fixture'})")
        if not closeable:
            page.wait_for_function("window.__reports.some(x => x.result?.code === 'waiting_announcement')", timeout=12000)
            assert page.evaluate('window.claimClicks') == 0
            page.evaluate("document.querySelector('[role=dialog]').remove()")
        page.wait_for_function("window.__reports.some(x => x.result?.status === 'success')", timeout=12000)
        assert page.evaluate('window.claimClicks') == 1
        assert page.locator('[role=dialog]').count() == 0
        browser.close()


@pytest.mark.parametrize(('label', 'success_text'), [
    ('前往每日签到中心', '签到操作已完成，奖励已发放。'),
    ('现在去完成签到任务', '恭喜！签到成功，积分增加。'),
    ('Check-in for daily rewards', 'Daily check-in completed successfully.'),
])
def test_site_script_matches_nested_checkin_label_and_reports_success(label, success_text):
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / 'browser-extension' / 'site.js'
    page_html = f'''<html><body><button id="claim"><span>{label}</span></button>
      <div id="result"></div><script>
      window.clicks=0;
      document.querySelector('#claim').addEventListener('click', () => {{
        window.clicks++;
        document.querySelector('#result').innerHTML='<strong>{success_text}</strong>';
      }});
      </script></body></html>'''
    with sync_playwright() as p:
        browser = _chrome(p)
        page = browser.new_page()
        page.set_content(page_html)
        page.evaluate('''() => {
          window.__reports=[];
          window.chrome={runtime:{
            onMessage:{addListener(fn){window.__listener=fn;}},
            sendMessage(message){
              window.__reports.push(message);
              if(message.type==='AI_SWITCH_CLICKED') return Promise.resolve({ok:true});
            }
          }};
        }''')
        page.add_script_tag(path=str(script))
        page.evaluate("window.__listener({type:'AI_SWITCH_CHECKIN',id:'success-fixture'})")
        page.wait_for_function("window.__reports.some(x => x.result?.status === 'success')", timeout=12000)
        assert page.evaluate('window.clicks') == 1
        assert page.evaluate("window.__reports.some(x => x.result?.code === 'verified_message')")
        browser.close()


def _chrome(playwright, *, persistent=False, **kwargs):
    try:
        if persistent:
            return playwright.chromium.launch_persistent_context(**kwargs)
        return playwright.chromium.launch(channel='chrome', headless=True)
    except Exception as exc:
        pytest.skip('local Chrome is unavailable: ' + type(exc).__name__)


class _Page(BaseHTTPRequestHandler):
    clicks = 0
    outcome = 'success'
    logged_in = False

    def do_GET(self):
        if self.path == '/login' and not type(self).logged_in:
            body = b'<input type="password"><button id="login">Log in</button><script>document.querySelector("#login").onclick=()=>fetch("/auth",{method:"POST"})</script>'
        else:
            body = (b'<button id="claim">Daily check-in</button><p id="result"></p>'
                    b'<script>document.querySelector("#claim").onclick=()=>{fetch("/claim",{method:"POST"})'
                    b'.then(r=>r.text()).then(x=>document.body.innerHTML=x)}</script>')
        if self.path == '/done':
            body = b'<p>Already checked in today</p><button>Daily check-in</button>'
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path == '/auth':
            type(self).logged_in = True
            self.send_response(204)
            self.end_headers()
            return
        type(self).clicks += 1
        body = {'success': b'<p>Check-in successful</p>',
                'negative': b'<p>Check-in failed: quota unavailable</p>',
                'silent': b'<p>Welcome</p>'}[type(self).outcome]
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def site():
    server = ThreadingHTTPServer(('127.0.0.1', 0), _Page)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _Page.clicks = 0
    _Page.outcome = 'success'
    _Page.logged_in = False
    yield f'http://127.0.0.1:{server.server_port}'
    server.shutdown()
    thread.join(timeout=2)


@pytest.mark.parametrize('scenario', ['queued', 'stale-server'])
def test_checkin_console_queues_for_existing_chrome_extension(site, monkeypatch, scenario):
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from playwright.sync_api import expect
    from werkzeug.serving import make_server
    from werkzeug.wrappers import Response
    from app import app

    vendor = data.add_vendor('Browser console fixture', 'custom', site, checkin_url=site, force_new=True)
    start_path = f"/api/vendors/{vendor['id']}/checkin-browser"
    if scenario == 'queued':
        disabled = data.add_vendor('Browser disabled fixture', 'custom', site, checkin_url=site,
                                   browser_checkin_enabled=False, force_new=True)
        invalid = data.add_vendor('Browser invalid fixture', 'custom', site, checkin_url='ftp://example.test/checkin',
                                  force_new=True)
        manual_only = data.add_vendor('Manual check-in fixture', 'custom', site,
                                      browser_checkin_enabled=False, force_new=True)
        unavailable = data.add_vendor('Unavailable check-in fixture', 'custom', site,
                                      checkin_url=site, force_new=True)
        data.update_vendor(unavailable['id'], availability={'reachable': False, 'error': 'fixture_unreachable'})
        data.add_key(manual_only['id'], 'checkin-only', 'fixture-checkin-token')
        monkeypatch.setattr('app.reconcile_all_async', lambda: None)

    def service(environ, start_response):
        if scenario == 'stale-server' and environ['PATH_INFO'] in (start_path, '/api/checkin/browser/jobs'):
            return Response('{"error":"not found"}', 404, mimetype='application/json')(environ, start_response)
        return app(environ, start_response)

    server = make_server('127.0.0.1', 0, service, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f'http://127.0.0.1:{server.server_port}'
    try:
        with sync_playwright() as p:
            browser = _chrome(p)
            context = browser.new_context(locale='en-US')
            context.route('**/*', lambda route: route.continue_() if route.request.url.startswith((origin + '/', site + '/')) else route.abort())
            page = context.new_page()
            page.goto(origin)
            dialogs = []
            def accept_dialog(dialog):
                dialogs.append((dialog.type, dialog.message))
                dialog.accept()
            page.on('dialog', accept_dialog)
            extra_pages = []
            context.on('page', lambda opened: extra_pages.append(opened))
            page.evaluate("switchView('checkin')")
            row = page.locator('#checkinBody tr').filter(has_text='Browser console fixture')
            if scenario == 'queued':
                support = page.locator('#browserCheckinFilter')
                disabled_row = page.locator('#checkinBody tr').filter(has_text='Browser disabled fixture')
                invalid_row = page.locator('#checkinBody tr').filter(has_text='Browser invalid fixture')
                manual_row = page.locator('#checkinBody tr').filter(has_text='Manual check-in fixture')
                unavailable_row = page.locator('#checkinBody tr').filter(has_text='Unavailable check-in fixture')
                expect(row).to_be_visible()
                expect(row.locator('button[onclick^="startBrowserCheckin("]')).to_be_visible()
                expect(unavailable_row.locator('button[onclick^="startBrowserCheckin("]')).to_have_count(0)
                wrap = page.locator('.checkin-table-wrap')
                assert wrap.evaluate('(el) => el.scrollWidth <= el.clientWidth')
                expect(row.locator('.checkin-actions button').first).to_be_in_viewport()
                support.select_option('yes')
                expect(row).to_be_visible()
                expect(disabled_row).to_have_count(0)
                expect(invalid_row).to_have_count(0)
                expect(manual_row).to_have_count(0)
                support.select_option('no')
                expect(row).to_have_count(0)
                expect(disabled_row).to_be_visible()
                expect(invalid_row).to_be_visible()
                expect(manual_row).to_be_visible()
                expect(manual_row.locator('[data-checkin-setting="checkin_enabled"]')).to_be_visible()
                expect(manual_row.locator('[data-checkin-setting="browser_checkin_enabled"]')).to_have_count(0)
                expect(manual_row.locator('button[onclick^="startBrowserCheckin("]')).to_have_count(0)
                expect(disabled_row.locator('button[onclick^="startBrowserCheckin("]')).to_have_count(0)
                expect(disabled_row.get_by_role('button', name=page.evaluate("_('checkin.openUrl')"), exact=True)).to_be_visible()
                edit_requests = []
                page.on('request', lambda request: edit_requests.append(request.url))
                disabled_row.locator('button[onclick^="editVendorById("]').click()
                toggle = page.locator('#vendorBrowserCheckinEnabled')
                expect(toggle).not_to_be_checked()
                assert not any('/api/vendors/' + disabled['id'] + '/detail' in url for url in edit_requests)
                toggle.check()
                page.locator('#vendorSaveBtn').click()
                expect(disabled_row).to_have_count(0)
                assert data.get_vendor(disabled['id'])['browser_checkin_enabled'] is True
                support.select_option('yes')
                expect(disabled_row).to_be_visible()
                disabled_row.locator('button[onclick^="editVendorById("]').click()
                toggle.uncheck()
                page.locator('#vendorSaveBtn').click()
                expect(disabled_row).to_have_count(0)
                assert data.get_vendor(disabled['id'])['browser_checkin_enabled'] is False
                assert not browser_checkin.supports_browser_checkin(data.get_vendor(invalid['id']))
                support.select_option('all')
                dialog_count = len(dialogs)
                row.locator('[data-checkin-setting="checkin_enabled"]').click()
                assert len(dialogs) == dialog_count + 1
                assert dialogs[-1][0] == 'confirm'
                expect(row.locator('[data-checkin-setting="checkin_enabled"]')).to_contain_text(page.evaluate("_('checkin.enable')"))
                expect(row.locator('[data-checkin-setting="checkin_enabled"]')).to_have_attribute('aria-pressed', 'false')
                expect(row.locator('[data-checkin-setting="browser_checkin_enabled"]')).to_be_visible()
                assert data.get_vendor(vendor['id'])['checkin_enabled'] is False
                assert data.get_vendor(vendor['id'])['browser_checkin_enabled'] is False
                expect(row.locator('button[onclick^="startBrowserCheckin("]')).to_have_count(0)
                confirms_before_enable = len(dialogs)
                row.locator('[data-checkin-setting="checkin_enabled"]').click()
                expect(row.locator('[data-checkin-setting="checkin_enabled"]')).to_have_attribute('aria-pressed', 'true')
                assert len(dialogs) == confirms_before_enable
                assert page.evaluate("_('checkin.disable')") in row.locator('[data-checkin-setting="checkin_enabled"]').inner_text()
                assert data.get_vendor(vendor['id'])['checkin_enabled'] is True
                assert data.get_vendor(vendor['id'])['browser_checkin_enabled'] is False
                row.locator('[data-checkin-setting="browser_checkin_enabled"]').click()
                expect(row.locator('[data-checkin-setting="browser_checkin_enabled"]')).to_have_attribute('aria-pressed', 'true')
                assert data.get_vendor(vendor['id'])['checkin_enabled'] is True
                assert data.get_vendor(vendor['id'])['browser_checkin_enabled'] is True
                row.locator('[data-checkin-setting="browser_checkin_enabled"]').click()
                assert len(dialogs) == dialog_count + 2
                assert dialogs[-1][0] == 'confirm'
                expect(row.locator('[data-checkin-setting="browser_checkin_enabled"]')).to_contain_text(page.evaluate("_('checkin.browserEnable')"))
                expect(row.locator('[data-checkin-setting="browser_checkin_enabled"]')).to_have_attribute('aria-pressed', 'false')
                assert data.get_vendor(vendor['id'])['checkin_enabled'] is True
                assert data.get_vendor(vendor['id'])['browser_checkin_enabled'] is False
                confirms_before_enable = len(dialogs)
                row.locator('[data-checkin-setting="browser_checkin_enabled"]').click()
                expect(row.locator('[data-checkin-setting="browser_checkin_enabled"]')).to_have_attribute('aria-pressed', 'true')
                assert len(dialogs) == confirms_before_enable
                assert page.evaluate("_('checkin.browserDisable')") in row.locator('[data-checkin-setting="browser_checkin_enabled"]').inner_text()
                assert data.get_vendor(vendor['id'])['browser_checkin_enabled'] is True
            with page.expect_response(lambda response:
                    response.request.method == 'POST' and response.url == origin + start_path) as started:
                if scenario == 'queued':
                    page.locator('#browserCheckinAllBtn').click()
                else:
                    row.locator('button[onclick^="startBrowserCheckin("]').click()
            assert started.value.status == (404 if scenario == 'stale-server' else 202)
            if scenario == 'queued':
                job = started.value.json()
                assert job['status'] == 'queued'
                pattern = 'http://127.0.0.1/*'
                assert page.request.post(origin + '/api/checkin/browser/extension/next',
                                         data={'origins': []}).json()['task'] is None
                pending = browser_checkin.get_job(job['id'])
                assert pending['status'] == 'needs_permission'
                claimed = page.request.post(origin + '/api/checkin/browser/extension/next',
                                            data={'origins': [pattern]}).json()['task']
                assert claimed == {'id': job['id'], 'vendor_id': vendor['id'], 'key_id': '', 'account_id': '', 'url': site,
                                   'origin': pattern, 'script': ''}
                assert page.request.post(origin + '/api/checkin/browser/extension/next',
                                         data={'origins': [pattern]}).json()['task'] is None
                assert page.request.post(origin + '/api/checkin/browser/jobs/' + job['id'] + '/extension-update',
                                         data={'status': 'verifying', 'clicked': True}).status == 200
                assert page.request.post(origin + '/api/checkin/browser/jobs/' + job['id'] + '/extension-update',
                                         data={'status': 'success', 'code': 'verified_message', 'clicked': True}).status == 200
                job = browser_checkin.get_job(job['id'])
                assert (job['status'], job['code'], job['clicked']) == ('success', 'verified_message', True)
                assert data.get_vendor(vendor['id'])['checkin_log'][job['date']]['status'] == 'success'
                data.add_key(vendor['id'], 'fixture-account', 'fixture-account-token')
                page.evaluate('loadCheckinPage()')
                expect(row).to_be_visible()
                page.locator('#checkinHideDone').check()
                expect(row).to_have_count(0)
                expect(disabled_row).to_be_visible()
                expect(invalid_row).to_be_visible()
                expect(manual_row).to_be_visible()
                page.locator('#checkinHideDone').uncheck()
                expect(row).to_be_visible()
                expect(row.locator('button[onclick^="doVendorCheckin("]')).to_have_count(0)
                expect(row.locator('button[onclick^="doVendorKeyCheckin("]')).to_have_count(0)
                expect(row.locator('button[onclick^="startBrowserCheckin("]')).to_have_count(0)
                expect(row.locator('button[onclick^="startVendorKeyBrowserCheckin("]')).to_have_count(0)
                # API keys are not login accounts or independent check-in rows.
                expect(row.locator('[data-checkin-key]')).to_have_count(0)
                # Browser verification has its own localized success label.
                expect(row.locator('td').nth(2).locator('.badge-ok')).to_be_visible()
                assert page.evaluate('(id) => vendorCheckedInToday(_checkinVendors.find(v => v.id === id), checkinToday())', vendor['id'])
                expect(page.locator('#browserCheckinAllBtn')).to_be_enabled()
                # The actual history dialog retains a Key failure even when
                # the vendor/site confirms success on the same calendar day.
                history_key = data.get_vendor(vendor['id'])['keys'][0]
                data.record_key_checkin(vendor['id'], history_key['id'], job['date'], {
                    'status': 'unverified', 'error': 'verification_timeout', 'method': 'browser_script',
                })
                data.record_checkin(vendor['id'], '2026-01-01', {'status': 'done'})
                page.evaluate('loadCheckinPage()')
                expect(row.locator('button[onclick^="showCheckinHistory("]')).to_be_visible()
                page.evaluate('''({vid,day}) => {
                  window._checkinData[vid] ||= {};
                  window._checkinData[vid].siteRecords = [{date:day,reward:7}];
                }''', {'vid': vendor['id'], 'day': job['date']})
                row.locator('button[onclick^="showCheckinHistory("]').click()
                history = page.locator('#costModal')
                expect(history).to_be_visible()
                expect(history.get_by_role('columnheader', name=page.evaluate("_('checkin.hMethod')"), exact=True)).to_be_visible()
                expect(history.get_by_role('columnheader', name=page.evaluate("_('checkin.hReason')"), exact=True)).to_be_visible()
                expect(history).to_contain_text(page.evaluate("_('checkin.method.browser')"))
                expect(history).to_contain_text(page.evaluate("_('checkin.method.browser_script')"))
                expect(history).to_contain_text(page.evaluate("_('checkin.method.unknown')"))
                expect(history).to_contain_text(page.evaluate("_('checkin.browserCode.verification_timeout')"))
                expect(history.locator('tbody tr')).to_have_count(3)
                page.evaluate('_costModalClose()')
                assert [j['vendor_id'] for j in browser_checkin.jobs()] == [vendor['id']]
                page.route('**/api/checkin/browser/jobs', lambda route: route.fulfill(json={'jobs': []}))
                page.reload()
                expect(row).to_be_visible()
                page.locator('#checkinHideDone').check()
                expect(row).to_have_count(0)
                page.locator('#checkinHideDone').uncheck()
            else:
                hint = row.get_by_role('status')
                hint.wait_for()
                assert page.evaluate("_('checkin.browserRouteUnavailable')") in hint.inner_text()
                assert browser_checkin.jobs() == []
            assert context.pages == [page]
            assert extra_pages == []
            with context.expect_page() as manual:
                row.get_by_role('button', name=page.evaluate("_('checkin.openUrl')"), exact=True).click()
            tab = manual.value
            tab.wait_for_url(site + '/')
            assert tab.locator('#claim').is_visible()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_extension_update_cannot_reverse_click_or_update_terminal_job(monkeypatch):
    with data.edit_kv_payload(browser_checkin.STORE, {}) as rows:
        rows['job'] = {'id': 'job', 'vendor_id': 'v1', 'status': 'queued', 'heartbeat': time.time(), 'clicked': False}
    assert browser_checkin.extension_update('job', {'status': 'success', 'code': 'verified_message'}) is None
    assert browser_checkin.extension_update('job', {'status': 'verifying', 'clicked': True})['clicked'] is True
    assert browser_checkin.extension_update('job', {'status': 'verifying', 'clicked': False})['clicked'] is True
    assert browser_checkin.extension_update('job', {'status': 'success', 'code': 'verified_message'})['status'] == 'success'
    assert browser_checkin.extension_update('job', {'status': 'failed'}) is None


def test_extension_done_result_persists_as_today_success(monkeypatch):
    with data.edit_kv_payload(browser_checkin.STORE, {}) as rows:
        rows['already-done'] = {'id': 'already-done', 'vendor_id': 'v1', 'status': 'opening',
                                'heartbeat': time.time(), 'clicked': False}
    recorded = []
    monkeypatch.setattr(data, 'record_checkin', lambda *args: recorded.append(args))
    result = browser_checkin.extension_update('already-done', {'status': 'done', 'code': 'verified_today'})
    assert result['status'] == 'done'
    assert recorded and recorded[0][0] == 'v1'
    assert recorded[0][2]['status'] == 'done'


def test_extension_site_patterns_are_exact_deduplicated_and_omit_invalid_urls(monkeypatch):
    vendors = [
        {'id': '1', 'checkin_url': 'https://a.example.test:8443/path'},
        {'id': '2', 'checkin_url': 'https://a.example.test/other'},
        {'id': '3', 'checkin_url': 'https://user:secret@bad.example.test/'},
        {'id': '4', 'checkin_url': 'javascript:alert(1)'},
        {'id': '5', 'checkin_url': 'http://[::1]:9000/checkin'},
        {'id': '6', 'checkin_url': 'https://xn--bcher-kva.example/checkin'},
        {'id': '7', 'archived': True, 'checkin_url': 'https://archived.example.test/'},
    ]
    monkeypatch.setattr(data, 'get_vendors', lambda: vendors)
    assert browser_checkin.extension_sites() == [
        'http://[::1]/*', 'https://a.example.test/*', 'https://xn--bcher-kva.example/*']


def test_extension_site_patterns_reject_ambiguous_or_noncanonical_numeric_hosts():
    for url in ('https://0177.0.0.1/x', 'https://127.1/x', 'https://example.test\\@evil.test/x',
                'https://example.test/%0a@evil.test'):
        assert browser_checkin._checkin_site({'checkin_url': url}) is None


def test_vendor_can_disable_browser_checkin_and_default_is_backward_compatible(monkeypatch):
    enabled = {'id': 'enabled', 'checkin_url': 'https://enabled.example/checkin'}
    disabled = {'id': 'disabled', 'checkin_url': 'https://disabled.example/checkin', 'browser_checkin_enabled': False}
    monkeypatch.setattr(data, 'get_vendors', lambda: [enabled, disabled])
    assert browser_checkin.extension_sites() == ['https://enabled.example/*']
    assert browser_checkin._checkin_site(enabled) is not None
    assert browser_checkin._checkin_site(disabled) is None


def test_vendor_api_persists_browser_checkin_flag_and_rejects_disabled_tasks(monkeypatch):
    from app import app
    monkeypatch.setattr('app.reconcile_all_async', lambda: None)
    client = app.test_client()
    response = client.post('/api/vendors', json={
        'name': 'Fixture', 'api_url': 'https://api.example/v1',
        'checkin_url': 'https://site.example/checkin', 'browser_checkin_enabled': False,
    })
    assert response.status_code == 201
    vendor_id = response.json['id']
    path = '/api/vendors/' + vendor_id
    assert data.get_vendor(vendor_id)['browser_checkin_enabled'] is False
    assert client.get('/api/vendors').json['vendors'][0]['supports_browser_checkin'] is True
    assert client.post(path + '/checkin-browser', json={}).json['error'] == 'browser_checkin_disabled'
    assert client.put(path, json={'browser_checkin_enabled': 'false'}).status_code == 400
    assert client.put(path, json={'browser_checkin_enabled': True}).status_code == 200
    assert client.get('/api/vendors').json['vendors'][0]['supports_browser_checkin'] is True
    settings_path = path + '/checkin-settings'
    assert client.patch(settings_path, json={'checkin_enabled': False}).status_code == 200
    saved = data.get_vendor(vendor_id)
    assert saved['checkin_enabled'] is False and saved['browser_checkin_enabled'] is False
    assert browser_checkin.extension_sites() == []
    assert client.post(path + '/checkin-browser', json={}).json['error'] == 'checkin_disabled'
    assert client.put(path, json={'checkin_enabled': 'no'}).status_code == 400
    assert client.patch(settings_path, json={'browser_checkin_enabled': True}).status_code == 200
    saved = data.get_vendor(vendor_id)
    assert saved['checkin_enabled'] is True and saved['browser_checkin_enabled'] is True
    assert client.patch(settings_path, json={'browser_checkin_enabled': False}).status_code == 200
    assert data.get_vendor(vendor_id)['checkin_enabled'] is True
    assert client.patch(settings_path, json={'checkin_enabled': True}).status_code == 200
    assert data.get_vendor(vendor_id)['browser_checkin_enabled'] is False
    assert client.patch(settings_path, json={'browser_checkin_enabled': True}).status_code == 200
    assert client.post(path + '/checkin-browser', json={}).status_code == 202
    assert client.put(path, json={'browser_checkin_enabled': False}).status_code == 200
    assert browser_checkin.extension_next(['https://site.example/*'])['task'] is None


def test_vendor_without_browser_capability_cannot_enable_browser_checkin(monkeypatch):
    from app import app
    monkeypatch.setattr('app.reconcile_all_async', lambda: None)
    vendor = data.add_vendor('No browser capability', 'custom', 'https://api.example/v1', force_new=True)
    client = app.test_client()
    path = '/api/vendors/' + vendor['id']
    assert client.patch(path + '/checkin-settings', json={'browser_checkin_enabled': True}).status_code == 400
    assert client.put(path, json={'browser_checkin_enabled': True}).status_code == 400
    assert data.get_vendor(vendor['id'])['browser_checkin_enabled'] is True


def test_vendor_browser_script_and_account_checkins_are_isolated(monkeypatch):
    from app import app
    monkeypatch.setattr('app.reconcile_all_async', lambda: None)
    client = app.test_client()
    response = client.post('/api/vendors', json={
        'name': 'Multi account fixture', 'api_url': 'https://api.example/v1',
        'checkin_url': 'https://site.example/checkin', 'browser_checkin_script': "return {status:'success', code:'verified'};",
    })
    assert response.status_code == 201
    vendor_id = response.json['id']
    one = data.add_key(vendor_id, 'account-one', 'fixture-account-one')
    two = data.add_key(vendor_id, 'account-two', 'fixture-account-two')
    path = '/api/vendors/' + vendor_id
    saved = client.get('/api/vendors').json['vendors'][0]
    assert saved['browser_checkin_script'] == "return {status:'success', code:'verified'};"
    assert client.put(path, json={'browser_checkin_script': "return {status:'done', code:'already_checked_in'};"}).status_code == 200
    assert data.get_vendor(vendor_id)['browser_checkin_script'] == "return {status:'done', code:'already_checked_in'};"
    assert client.put(path, json={'browser_checkin_script': "return {status:'success', code:'verified'};"}).status_code == 200

    first = client.post(path + '/checkin-browser', json={'key_id': one['id']})
    second = client.post(path + '/checkin-browser', json={'key_id': two['id']})
    assert first.status_code == second.status_code == 202
    assert first.json['id'] != second.json['id']
    assert first.json['key_id'] == one['id'] and second.json['key_id'] == two['id']
    claimed = client.post('/api/checkin/browser/extension/next', json={'origins': ['https://site.example/*']}).json['task']
    assert claimed['key_id'] in (one['id'], two['id'])
    assert claimed['script'] == "return {status:'success', code:'verified'};"
    assert 'fixture-account' not in json.dumps(claimed)

    with data.edit_kv_payload(browser_checkin.STORE, {}) as rows:
        for row in rows.values():
            row.update(status='verifying', clicked=True, heartbeat=time.time())
    for job in (first.json, second.json):
        assert browser_checkin.extension_update(job['id'], {'status': 'success', 'code': 'verified', 'clicked': True})
    persisted = data.get_vendor(vendor_id)
    assert persisted['keys'][0]['checkin_log'][first.json['date']]['status'] == 'success'
    assert persisted['keys'][1]['checkin_log'][second.json['date']]['status'] == 'success'
    assert 'checkin_log' not in persisted

    assert client.put(path, json={'browser_checkin_script': 'x' * 20001}).status_code == 400
    assert client.patch(path + '/checkin-settings', json={'browser_checkin_script': 'x' * 20001}).status_code == 400


def test_extension_claim_does_not_open_until_matching_permission(monkeypatch):
    vendor = {'id': 'v1', 'checkin_url': 'https://check.example.test/checkin', 'archived': False}
    monkeypatch.setattr(data, 'get_vendors', lambda: [vendor])
    saved = {'j1': {'id': 'j1', 'vendor_id': 'v1', 'status': 'queued', 'clicked': False,
                    'cancel_requested': False, 'heartbeat': time.time()}}
    monkeypatch.setattr(data, 'load_kv_payload', lambda *_: saved)
    class Edit:
        def __enter__(self): return saved
        def __exit__(self, *_): return False
    monkeypatch.setattr(data, 'edit_kv_payload', lambda *_: Edit())
    assert browser_checkin.extension_next([])['task'] is None
    assert saved['j1']['status'] == 'needs_permission'
    assert browser_checkin.extension_next(['https://other.example.test/*'])['task'] is None
    assert saved['j1']['status'] == 'needs_permission'
    task = browser_checkin.extension_next(['https://check.example.test/*'])['task']
    assert task['url'] == vendor['checkin_url']
    assert saved['j1']['status'] == 'opening'


def test_extension_next_route_requires_posted_permission_inventory():
    from app import app
    client = app.test_client()
    assert client.get('/api/checkin/browser/extension/next').status_code == 405
    assert client.post('/api/checkin/browser/extension/next', json={}).status_code == 400


def test_extension_sites_route_returns_deduplicated_exact_origins(monkeypatch):
    from app import app
    monkeypatch.setattr(data, 'get_vendors', lambda: [
        {'id': 'a', 'checkin_url': 'https://one.example.test/checkin'},
        {'id': 'b', 'checkin_url': 'https://one.example.test:9443/claim'},
        {'id': 'c', 'checkin_url': 'javascript:alert(1)'},
        {'id': 'd', 'archived': True, 'checkin_url': 'https://old.example.test/'},
    ])
    response = app.test_client().get('/api/checkin/browser/extension/sites')
    assert response.status_code == 200
    assert response.json == {'origins': ['https://one.example.test/*']}


def test_api_start_and_status_do_not_expose_url_or_token(monkeypatch, tmp_path):
    from app import app
    monkeypatch.setattr(data, 'get_vendor', lambda _vid: {
        'id': 'v1', 'name': 'Fixture', 'checkin_url': 'http://example.test/checkin?private=1', 'archived': False,
    })
    monkeypatch.setattr(data, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(data, 'load_kv_payload', lambda *_args: {})
    monkeypatch.setattr(data, 'edit_kv_payload', lambda *_args: __import__('contextlib').nullcontext({}))
    client = app.test_client()
    response = client.post('/api/vendors/v1/checkin-browser', json={})
    assert response.status_code == 202
    body = response.get_json()
    assert body['status'] == 'queued'
    assert 'private' not in response.get_data(as_text=True)
    status = client.get('/api/checkin/browser/jobs')
    assert status.status_code == 200
    assert 'private' not in status.get_data(as_text=True)


def test_read_only_prevents_browser_start(monkeypatch):
    monkeypatch.setattr(data, 'is_read_only', lambda: True)
    with pytest.raises(ValueError, match='read_only'):
        browser_checkin.start('v1')


@pytest.mark.parametrize('vendor', [
    {'id': 'v1', 'checkin_url': 'https://check.example.test/', 'availability': {'reachable': False}},
    {'id': 'v1', 'checkin_url': 'https://check.example.test/', 'status': 'banned'},
])
def test_browser_checkin_rejects_unavailable_vendor(monkeypatch, vendor):
    monkeypatch.setattr(data, 'is_read_only', lambda: False)
    monkeypatch.setattr(data, 'get_vendor', lambda _vendor_id: vendor)
    with pytest.raises(ValueError, match='vendor_unavailable'):
        browser_checkin.start('v1')


def test_browser_checkin_rejects_already_checked_in_vendor_and_key(monkeypatch):
    today = browser_checkin._today()
    vendor = {'id': 'v1', 'checkin_url': 'https://check.example.test/', 'checkin_log': {
        today: {'status': 'success'},
    }}
    monkeypatch.setattr(data, 'is_read_only', lambda: False)
    monkeypatch.setattr(data, 'get_vendor', lambda _vendor_id: vendor)
    with pytest.raises(ValueError, match='already_checked_in'):
        browser_checkin.start('v1')

    vendor['checkin_log'] = {}
    vendor['keys'] = [{'id': 'k1', 'enabled': True, 'checkin_log': {today: {'status': 'done'}}}]
    monkeypatch.setattr(data, 'get_key', lambda _vendor_id, _key_id: vendor['keys'][0])
    with pytest.raises(ValueError, match='already_checked_in'):
        browser_checkin.start('v1', 'k1')


def test_checkin_date_uses_shanghai_midnight_boundary():
    from datetime import datetime, timezone
    from core.checkin_time import checkin_day
    assert checkin_day(datetime(2026, 12, 2, 15, 59, tzinfo=timezone.utc)) == '2026-12-02'
    assert checkin_day(datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)) == '2026-12-03'
    assert browser_checkin._today() == checkin_day()


def test_checkin_history_persists_method_and_failure_reason_on_vendor_and_key():
    vendor = data.add_vendor('History method fixture', 'custom', 'https://api.example/v1', force_new=True)
    key = data.add_key(vendor['id'], 'history-key', 'fixture-token')
    assert data.record_checkin(vendor['id'], '2026-12-02', {
        'status': 'failed', 'error': 'needs_turnstile', 'method': 'api', 'ts': 'ts',
    })['checkin_log']['2026-12-02'] == {
        'status': 'failed', 'reward': None, 'error': 'needs_turnstile', 'ts': 'ts', 'method': 'api',
    }
    assert data.record_key_checkin(vendor['id'], key['id'], '2026-12-03', {
        'status': 'unverified', 'error': 'verification_timeout', 'method': 'browser_script', 'ts': 'ts',
    })['checkin_log']['2026-12-03'] == {
        'status': 'unverified', 'reward': None, 'error': 'verification_timeout', 'ts': 'ts', 'method': 'browser_script',
    }
    # Legacy history receives an explicit unknown method, never a guessed one.
    data.record_checkin(vendor['id'], '2026-12-01', {'status': 'done'})
    assert data.get_vendor(vendor['id'])['checkin_log']['2026-12-01']['method'] == 'unknown'


def test_history_rows_merge_vendor_key_jobs_without_losing_failures():
    from pathlib import Path
    source = Path(__file__).resolve().parents[1] / 'static' / 'browser-checkin.js'
    script = source.read_text()
    assert 'append(vendor.checkin_log' in script
    assert 'append(key.checkin_log' in script
    assert "job.status === 'success'" not in script  # terminal failures are included too
    assert "includes(job.status)" in script
    template = (Path(__file__).resolve().parents[1] / 'templates' / 'index.html').read_text()
    history = template[template.index('function showCheckinHistory'):template.index('function toggleSelectAll')]
    assert 'checkinHistoryRows(v)' in history
    assert "checkin.method.' + method" in history
    assert 'checkinHistoryReason(r)' in history


def test_checkin_page_rolls_live_state_over_at_shanghai_midnight():
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / 'static' / 'browser-checkin.js'
    with sync_playwright() as p:
        browser = _chrome(p)
        page = browser.new_page()
        page.set_content('<button id="browserCheckinAllBtn">Run all</button>')
        page.evaluate('''() => {
          const before = Date.UTC(2026, 11, 2, 15, 59);
          Date.now = () => window.mockNow || before;
          window.mockNow = before;
        }''')
        page.add_script_tag(path=str(script))
        page.evaluate('''() => {
          window._checkinVendors = [{id:'v1', checkin_last:'2026-12-02',
            checkin_log:{'2026-12-02':{status:'success',method:'api'}},
            keys:[{id:'k1',checkin_status:{checked_in_today:true,observed_date:'2026-12-02'},
              site_checkin_records:[{date:'2026-12-01',reward:3}],
              checkin_log:{'2026-12-02':{status:'failed',error:'verification_timeout',method:'browser'}}}]}];
          window._checkinData = {v1:{checkin:{checked_in_today:true,observed_date:'2026-12-02'}}};
          window._browserCheckinJobs = {v1:{vendor_id:'v1',date:'2026-12-02',status:'success'},
            'v1:k1':{vendor_id:'v1',key_id:'k1',date:'2026-12-02',status:'failed',code:'verification_timeout'},
            'v2':{vendor_id:'v2',date:'2026-12-02',status:'needs_login'}};
          window.renderCount=0; window.renderCheckinTable=()=>window.renderCount++;
        }''')
        assert page.evaluate("checkinToday(Date.UTC(2026,11,2,15,59))") == '2026-12-02'
        assert page.evaluate("checkinToday(Date.UTC(2026,11,2,16,0))") == '2026-12-03'
        assert page.evaluate("vendorCheckedInToday(_checkinVendors[0], '2026-12-02')") is True
        page.evaluate("window.mockNow=Date.UTC(2026,11,2,16,0)")
        page.wait_for_function('window.renderCount > 0', timeout=5000)
        assert page.evaluate("vendorCheckedInToday(_checkinVendors[0], '2026-12-03')") is False
        assert page.evaluate("checkinStatusDoneToday({checked_in_today:true}, '2026-12-03')") is False
        assert page.evaluate("checkinStatusDoneToday({__status:'done',observed_date:'2026-12-02'}, '2026-12-03')") is False
        assert page.evaluate("_checkinData.v1.checkin === undefined && _checkinVendors[0].keys[0].checkin_status === undefined")
        assert page.evaluate("_checkinVendors[0].checkin_log['2026-12-02'].status") == 'success'
        assert page.evaluate("_checkinVendors[0].keys[0].checkin_log['2026-12-02'].error") == 'verification_timeout'
        assert page.evaluate("_checkinVendors[0].keys[0].site_checkin_records[0].date") == '2026-12-01'
        assert page.evaluate("browserCheckinActive(_browserCheckinJobs.v2.status)") is True
        rows = page.evaluate("checkinHistoryRows(_checkinVendors[0]).map(x=>[x.status,x.method,x.error])")
        assert ['success', 'api', None] in rows
        assert ['success', 'unknown', None] in rows
        assert ['failed', 'browser', 'verification_timeout'] in rows
        browser.close()


def test_manual_api_checkin_stores_method_reason_and_beijing_observed_day(monkeypatch):
    from app import app
    vendor = data.add_vendor('API history fixture', 'custom', 'https://api.example/v1', force_new=True)
    key = data.add_key(vendor['id'], 'api-history-key', 'fixture-token')
    monkeypatch.setattr('core.balance.checkin', lambda *_args: {
        'claimed': False, 'error': 'needs_turnstile', 'needs_turnstile': True,
    })
    client = app.test_client()
    response = client.post('/api/vendors/' + vendor['id'] + '/keys/' + key['id'] + '/checkin', json={})
    assert response.status_code == 200
    record = data.get_key(vendor['id'], key['id'])['checkin_log'][browser_checkin._today()]
    assert record['method'] == 'api'
    assert record['error'] == 'needs_turnstile'
    assert response.json['status'] == 'failed'


def test_api_checkin_status_marks_the_date_when_it_was_observed(monkeypatch):
    from app import app
    vendor = data.add_vendor('Observed date fixture', 'custom', 'https://api.example/v1', force_new=True)
    key = data.add_key(vendor['id'], 'observed-date-key', 'fixture-token')
    monkeypatch.setattr('core.balance.checkin_status', lambda *_args: {'checked_in_today': True})
    response = app.test_client().get('/api/vendors/' + vendor['id'] + '/keys/' + key['id'] + '/checkin-status')
    assert response.status_code == 200
    assert response.json['observed_date'] == browser_checkin._today()


def test_browser_checkin_job_uses_shanghai_date_and_records_method(monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setattr(data, 'is_read_only', lambda: False)
    vendor = {'id': 'v-shanghai', 'checkin_url': 'https://check.example.test/',
              'browser_checkin_script': 'return {status:"done"};'}
    monkeypatch.setattr(data, 'get_vendor', lambda _vendor_id: vendor)
    with data.edit_kv_payload(browser_checkin.STORE, {}) as rows:
        rows.clear()
    job = browser_checkin.start('v-shanghai')
    assert job['date'] == browser_checkin._today()
    assert job['method'] == 'browser_script'
    utc_near_midnight = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
    from core.checkin_time import checkin_day
    assert checkin_day(utc_near_midnight) == '2026-12-03'


def test_browser_checkin_timeout_marks_failed_and_emits_stop_signal(monkeypatch):
    job = {'id': 'timed-out', 'vendor_id': 'v1', 'key_id': 'k1', 'status': 'needs_captcha',
           'heartbeat': time.time(), 'cancel_requested': False, 'clicked': True}
    saved = {'timed-out': job}
    monkeypatch.setattr(data, 'load_kv_payload', lambda *_args: saved)
    class Edit:
        def __enter__(self): return saved
        def __exit__(self, *_args): return False
    monkeypatch.setattr(data, 'edit_kv_payload', lambda *_args: Edit())
    recorded = []
    monkeypatch.setattr(data, 'record_key_checkin', lambda *args: recorded.append(args))
    result = browser_checkin.cancel('timed-out', timeout=True)
    assert result['status'] == 'failed'
    assert result['code'] == 'timeout'
    assert result['cancel_requested'] is False
    assert recorded and recorded[0][1] == 'k1' and recorded[0][3]['error'] == 'timeout'
    response = browser_checkin.extension_next([])
    assert response['cancel_ids'] == ['timed-out']
    assert response['task'] is None


def test_browser_checkin_snapshot_allows_five_minute_task_window(monkeypatch):
    now = time.time()
    assert browser_checkin._snapshot({'status': 'needs_login', 'heartbeat': now - 299})['status'] == 'needs_login'
    assert browser_checkin._snapshot({'status': 'needs_login', 'heartbeat': now - 331})['status'] == 'interrupted'


def test_browser_checkin_batch_timeout_continues_to_next_candidate():
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / 'static' / 'browser-checkin.js'
    with sync_playwright() as p:
        browser = _chrome(p)
        page = browser.new_page()
        page.set_content('<button id="browserCheckinAllBtn">Run all</button>')
        page.evaluate('''() => {
          window.$=id=>document.getElementById(id);
          window._checkinVendors = [
            {id:'one',checkin_url:'https://one.example/checkin',supports_browser_checkin:true},
            {id:'two',checkin_url:'https://two.example/checkin',supports_browser_checkin:true}
          ];
          window._checkinData={}; window.runIds=[]; window.cancelIds=[]; window.clock=0; window.timers=[];
          window.vendorSupportsBrowserCheckin = v => v.supports_browser_checkin;
          window.vendorUnavailableForBrowserCheckin = () => false;
          window.vendorCheckedInToday = () => false;
          window.renderCheckinTable=()=>{}; window.showToast=()=>{}; window._=x=>x;
          const realSetTimeout=window.setTimeout.bind(window), realClearTimeout=window.clearTimeout.bind(window);
          window.setTimeout=(fn,ms)=>realSetTimeout(fn,Math.min(ms,1));
          window.clearTimeout=id=>realClearTimeout(id);
          window.api=async (path,opts={})=>{
            if(path.includes('/checkin-browser')) { const id=path.includes('/one/')?'one':'two'; window.runIds.push(id); return {id:id+'-job',vendor_id:id,status:'queued',date:'2026-12-02'}; }
            if(path.includes('/extension-update')) return {ok:true};
            if(path.includes('/cancel')) { window.cancelIds.push(path); window._browserCheckinJobs.one={id:'one-job',vendor_id:'one',status:'failed',code:'timeout',date:'2026-12-02'}; return {status:'failed',code:'timeout'}; }
            if(path==='/api/checkin/browser/jobs') return {jobs:window.runIds.map(id=>({id:id+'-job',vendor_id:id,status:id==='two'?'success':window._browserCheckinJobs.one?.status||'queued',date:'2026-12-02'}))};
            return {};
          };
        }''')
        page.add_script_tag(path=str(script))
        page.evaluate('BROWSER_CHECKIN_TIMEOUT_MS=10')
        page.evaluate('window.batchPromise=browserCheckinAll()')
        page.wait_for_function('window.runIds.length===2', timeout=5000)
        page.wait_for_function("document.getElementById('browserCheckinAllBtn').disabled===false", timeout=5000)
        assert page.evaluate('window.runIds') == ['one', 'two']
        assert len(page.evaluate('window.cancelIds')) == 1
        browser.close()


def test_extension_stop_signal_removes_site_tab_and_persisted_task():
    from pathlib import Path
    worker = (Path(__file__).resolve().parents[1] / 'browser-extension' / 'worker.js').read_text()
    stop = worker[worker.index("if (message?.type === 'AI_SWITCH_STOP'"):]
    assert 'stopTask(message.id)' in stop
    cleanup = worker[worker.index('async function stopTask'):worker.index('async function runTask')]
    assert 'chrome.tabs.remove(task.siteTabId)' in cleanup
    assert 'active.delete(id)' in cleanup and 'delete tasks[id]' in cleanup


def test_cancellation_only_marks_intent():
    with data.edit_kv_payload(browser_checkin.STORE, {}) as rows:
        rows['job'] = {'id': 'job', 'vendor_id': 'v1', 'status': 'verifying', 'heartbeat': __import__('time').time(),
                       'cancel_requested': False}
    result = browser_checkin.cancel('job')
    assert result['status'] == 'verifying'
    assert result['cancel_requested'] is True

import threading
from werkzeug.serving import make_server
import pytest

from app import app
from core import monitoring


def test_monitoring_center_renders_api_agent_and_cooperative_end(monkeypatch):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.skip('Playwright is not installed')
    app.config['TESTING'] = True
    monitoring.upsert_agent('browser-agent', {
        'name':'Browser fixture', 'backend':'fixture', 'task':'UI lifecycle test', 'status':'running'
    })
    from core import native_monitoring
    inventory = native_monitoring.engine_inventory
    release = threading.Event()
    scans = []

    def slow_inventory(*args):
        scans.append(True)
        assert release.wait(30)
        return inventory(*args)

    monkeypatch.setattr(native_monitoring, 'engine_inventory', slow_inventory)
    server=make_server('127.0.0.1', 0, app, threaded=True)
    thread=threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as p:
            try:
                browser=p.chromium.launch(channel='chrome', headless=True)
            except Exception as exc:
                pytest.skip('Local Chrome is unavailable: ' + type(exc).__name__)
            page=browser.new_page(locale='zh-CN')
            page.add_init_script("localStorage.setItem('aiswitch_onboarding_skip','1'); localStorage.setItem('aiswitch_view','dashboard');")
            monitor_polls=[]
            page.on('response', lambda response: monitor_polls.append(response.url)
                    if '/api/monitoring/sessions' in response.url else None)
            page.on('dialog', lambda dialog: dialog.accept())
            page.goto(f'http://127.0.0.1:{server.server_port}/', wait_until='domcontentloaded')
            page.locator('.nav-item[data-view="monitoring"]').click()
            page.locator('.monitor-map-root').get_by_text('AI-SWITCH').wait_for(timeout=5000)
            # Check a real refresh while the first scan is still blocked.
            with page.expect_response('**/api/monitoring/sessions', timeout=8000):
                page.get_by_text('Browser fixture').wait_for(timeout=5000)
            assert len(monitor_polls) >= 2 and len(scans) == 1
            page.evaluate('clearInterval(_monitorRefreshTimer)')
            release.set()
            page.locator('#monitorEngines .monitor-engine-card').first.wait_for(timeout=15000)
            assert page.locator('#monitorEngines .monitor-engine-card').count() == len(__import__('backends').get_all())
            page.route('**/api/monitoring/engines', lambda route: route.fulfill(
                status=404, content_type='application/json', body='{"error":"not found"}'))
            page.evaluate('loadMonitoringCenter()')
            page.locator('#monitorEngines').get_by_text('当前服务进程中不可用', exact=False).wait_for(timeout=5000)
            assert page.locator('.monitor-map-root').is_visible()
            assert not page.locator('#monitorEngineCount').inner_text()
            page.get_by_role('button', name='请求结束').click()
            page.get_by_text('指令已发送，等待 Agent 确认').wait_for(timeout=5000)
            page.evaluate("""async () => {
              const response = await fetch('/api/monitoring/sessions', {method:'POST',
                headers:{'Content-Type':'application/json'},
                body:JSON.stringify({session_ids:['browser-live-session'],status:'open'})});
              if (response.status !== 202) throw new Error('session heartbeat failed: '+response.status);
              await loadMonitoringCenter();
            }""")
            page.get_by_text('browser-live-session', exact=True).wait_for(timeout=5000)
            page.get_by_text('1 当前打开', exact=False).wait_for(timeout=5000)
            assert page.locator('.monitor-map-branch').count() == 1
            assert page.locator('.monitor-tree-vendor').count() == 1
            assert page.locator('.monitor-tree-key').count() == 1
            assert page.locator('.monitor-tree-sessions .monitor-map-branch').count() == 1
            assert page.locator('.monitor-map-edges path').count() == 3
            page.locator('[data-monitor-leaf="browser-live-session"] > summary').click()
            page.locator('[data-session-detail="browser-live-session"] summary').click()
            page.locator('[data-session-detail="browser-live-session"] .monitor-session-history').get_by_text('open', exact=False).wait_for(timeout=3000)

            monkeypatch_vendor_sessions = [{
                'session_id':'map-a','source':'codex_cli','status':'open','active':True,
                'backend':'Codex','title':'Codex session','vendor_id':'v1','key_id':'k1',
                'vendor_name':'Provider One','key_name':'Key One','directory':'/project/a'
            },{
                'session_id':'map-b','source':'opencode','status':'running','active':True,
                'backend':'OpenCode','title':'OpenCode session','vendor_id':'v1','key_id':'k2',
                'vendor_name':'Provider One','key_name':'Key Two','directory':'/project/b'
            },{
                'session_id':'map-c','source':'opencode','status':'open','active':True,
                'backend':'OpenCode','title':'Second provider','vendor_id':'v2','key_id':'k3',
                'vendor_name':'Provider Two','key_name':'Key Three','directory':'/project/c'
            }]
            monkeypatch.setattr('core.native_monitoring.native_sessions', lambda: monkeypatch_vendor_sessions)
            page.locator('#monitorSearch').fill('')
            page.locator('#monitorStatusFilter').evaluate('(el) => {el.value=""}')
            page.locator('#monitorVendorFilter').select_option('')
            page.locator('#monitorKeyFilter').select_option('')
            page.evaluate('''rows => renderMonitorSessions({items:rows})''', monkeypatch_vendor_sessions)
            page.locator('[data-monitor-leaf="map-c"]').wait_for(timeout=3000)
            assert page.locator('.monitor-tree-vendor').count() == 2
            assert page.locator('.monitor-tree-key').count() == 3
            assert page.locator('.monitor-map-edges path').count() == 8
            page.locator('#monitorVendorFilter').select_option(label='Provider One')
            assert page.locator('.monitor-tree-vendor').count() == 1
            assert page.locator('.monitor-tree-key').count() == 2
            key_options=page.locator('#monitorKeyFilter').locator('option').all_text_contents()
            key_option=page.evaluate("""() => Array.from(document.querySelector('#monitorKeyFilter').options).find(o=>o.text.includes('Key Two'))?.value || ''""")
            assert key_option, key_options
            page.locator('#monitorKeyFilter').select_option(key_option)
            assert page.locator('.monitor-tree-vendor').count() == 1
            assert page.locator('.monitor-tree-key').count() == 1
            assert page.locator('.monitor-map-edges path').count() == 3
            await_filters = page.evaluate("""() => {
              const vendor=document.querySelector('.monitor-tree-vendor-node').getBoundingClientRect();
              const path=document.querySelector('.monitor-map-edges path').getAttribute('d');
              return {vendor:[vendor.left,vendor.top],path};
            }""")
            assert await_filters['path'].startswith('M ')

            page.set_viewport_size({'width':390,'height':1000})
            page.wait_for_timeout(100)
            mobile=page.evaluate("""() => ({
              width:document.documentElement.scrollWidth,
              viewport:innerWidth,
              direction:getComputedStyle(document.querySelector('.monitor-map')).getPropertyValue('--mindmap-direction').trim(),
              connectors:document.querySelectorAll('.monitor-map-edges path').length
            })""")
            assert mobile['width'] <= mobile['viewport']
            assert mobile['direction']=='vertical' and mobile['connectors']==3
            page.locator('#monitorVendorFilter').select_option('')
            page.locator('#monitorKeyFilter').select_option('')
            assert page.locator('.monitor-tree-vendor').count() == 2
            browser.close()
        detail=monitoring.get_agent('browser-agent')
        assert detail['commands'][-1]['command']=='end'
        assert detail['commands'][-1]['state']=='pending'
    finally:
        release.set()
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_monitoring_center_explains_unloaded_api_404():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.skip('Playwright is not installed')
    app.config['TESTING'] = True
    server=make_server('127.0.0.1', 0, app, threaded=True)
    thread=threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as p:
            try:
                browser=p.chromium.launch(channel='chrome', headless=True)
            except Exception as exc:
                pytest.skip('Local Chrome is unavailable: ' + type(exc).__name__)
            page=browser.new_page(locale='zh-CN')
            page.add_init_script("localStorage.setItem('aiswitch_onboarding_skip','1'); localStorage.setItem('aiswitch_view','dashboard');")
            page.route('**/api/monitoring/**', lambda route: route.fulfill(
                status=404, content_type='application/json', body='{"error":"not found"}'))
            page.goto(f'http://127.0.0.1:{server.server_port}/', wait_until='domcontentloaded')
            page.evaluate("switchView('monitoring')")
            page.locator('#monitorList').get_by_text('当前服务进程中不可用', exact=False).wait_for(timeout=10000)
            assert '重启 AI Switch 服务' in page.locator('#monitorList').inner_text()
            browser.close()
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()

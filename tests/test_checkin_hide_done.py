"""Supplier check-ins must not treat API keys as site login identities."""
import json
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _renderer():
    template = (ROOT / 'templates/index.html').read_text()
    start = template.index('function renderCheckinTable() {')
    end = template.index('\nfunction editVendorById(', start)
    return template[start:end]


def _setup():
    return '''
      window._checkinData = {};
      window._checkinVendors = [];
      window.$ = id => document.getElementById(id);
      window._ = key => key;
      window.esc = value => String(value == null ? '' : value);
      window._vendorTokenKey = () => null;
      window._availBadge = window._statusBadge = () => '';
      window.pagerRegister = window.pagerSignature = window.setPager = () => {};
      window.pagerSlice = (_key, rows) => ({rows, total: rows.length});
    '''


def _node(expression):
    code = '''
      global.window = global;
      const elements = {checkinBody: {innerHTML: ''}, checkinSummary: {textContent: ''},
        checkinHideDone: {checked: false}};
      global.document = {getElementById: id => elements[id], addEventListener() {}};
      global.setInterval = () => 0;
      global.setTimeout = () => 0;
      global.clearTimeout = () => {};
      global.showToast = () => {};
    ''' + _setup() + (ROOT / 'static/browser-checkin.js').read_text() + _renderer() + '\n' + expression
    output = subprocess.check_output(['node', '-e', code], cwd=ROOT, text=True, timeout=15)
    return json.loads(output)


@pytest.mark.parametrize('source', ['job-success', 'job-done', 'log', 'last', 'live'])
def test_hide_done_uses_supplier_result_not_key_completion(source):
    result = _node('''
      const today = checkinToday();
      const vendor = {id: 'v', name: 'Vendor', keys: [{id: 'k', name: 'API Key'}],
        checkin_url: 'https://example.test/checkin'};
      const source = ''' + json.dumps(source) + ''';
      if (source.startsWith('job-')) _browserCheckinJobs.v = {
        vendor_id: 'v', date: today, status: source.slice(4)};
      if (source === 'log') vendor.checkin_log = {[today]: {status: 'success', method: 'browser'}};
      if (source === 'last') vendor.checkin_last = today;
      if (source === 'live') _checkinData.v = {checkin: {observed_date: today, checked_in_today: true}};
      _checkinVendors = [vendor];
      renderCheckinTable();
      const before = elements.checkinBody.innerHTML;
      elements.checkinHideDone.checked = true;
      renderCheckinTable();
      const hidden = elements.checkinBody.innerHTML;
      elements.checkinHideDone.checked = false;
      renderCheckinTable();
      console.log(JSON.stringify({before: before.includes('data-vendor-id="v"'),
        hidden: !hidden.includes('data-vendor-id="v"'),
        restored: elements.checkinBody.innerHTML.includes('data-vendor-id="v"')}));
    ''')
    assert result == {'before': True, 'hidden': True, 'restored': True}


@pytest.mark.parametrize('status,old', [('failed', False), ('unverified', False),
                                      ('queued', False), ('done', True)])
def test_hide_done_keeps_failed_pending_and_yesterday_suppliers(status, old):
    result = _node('''
      const today = checkinToday();
      _checkinVendors = [{id: 'v', name: 'Vendor', keys: [{id: 'k', name: 'API Key'}]}];
      _browserCheckinJobs.v = {vendor_id: 'v',
        date: ''' + ("'2000-01-01'" if old else 'today') + ''', status: ''' + json.dumps(status) + '''};
      elements.checkinHideDone.checked = true;
      renderCheckinTable();
      console.log(JSON.stringify(elements.checkinBody.innerHTML.includes('data-vendor-id="v"')));
    ''')
    assert result is True


@pytest.mark.parametrize('key_count', [0, 1, 4])
def test_api_key_count_and_legacy_key_success_do_not_identify_login_accounts(key_count):
    result = _node('''
      const today = checkinToday();
      const keys = Array.from({length: ''' + str(key_count) + '''}, (_, index) => ({
        id: String(index), name: 'API Key ' + index, enabled: true,
        checkin_last: today, checkin_log: {[today]: {status: 'success'}}}));
      keys.forEach(key => _browserCheckinJobs['v:' + key.id] = {
        vendor_id: 'v', key_id: key.id, date: today, status: 'success'});
      _checkinVendors = [{id: 'v', name: 'Vendor', checkin_url: 'https://example.test/checkin', keys}];
      _vendorTokenKey = () => keys[0] || null;
      elements.checkinHideDone.checked = true;
      renderCheckinTable();
      const html = elements.checkinBody.innerHTML;
      console.log(JSON.stringify({vendor: html.includes('data-vendor-id="v"'),
        key_account_ui: html.includes('data-checkin-key'),
        key_checkin: html.includes('doVendorKeyCheckin') || html.includes('startVendorKeyBrowserCheckin'),
        supplier_checkin: html.includes('onclick="startBrowserCheckin(')}));
    ''')
    assert result == {'vendor': True, 'key_account_ui': False,
                      'key_checkin': False, 'supplier_checkin': True}


def test_supplier_filter_does_not_mutate_legacy_key_history():
    result = _node('''
      const today = checkinToday();
      _checkinVendors = [{id: 'v', name: 'Supplier', checkin_log: {[today]: {status: 'success'}},
        keys: [{id: 'old', name: 'Legacy key', checkin_log: {[today]: {status: 'failed'}}}]}];
      const original = JSON.stringify(_checkinVendors);
      elements.checkinHideDone.checked = true;
      renderCheckinTable();
      elements.checkinHideDone.checked = false;
      renderCheckinTable();
      console.log(JSON.stringify({unchanged: JSON.stringify(_checkinVendors) === original,
        legacy_history: checkinHistoryRows(_checkinVendors[0]).some(row => row.key_id === 'old' && row.status === 'failed')}));
    ''')
    assert result == {'unchanged': True, 'legacy_history': True}


def test_batch_queues_once_per_supplier_regardless_of_api_key_count():
    result = _node('''
      (async () => {
        const today = checkinToday();
        const keys = [{id: 'k1'}, {id: 'k2'}, {id: 'k3'}];
        _checkinVendors = [
          {id: 'one', checkin_url: 'https://one.example/checkin', keys},
          {id: 'two', checkin_url: 'https://two.example/checkin', keys: []},
          {id: 'done', checkin_url: 'https://done.example/checkin', keys, checkin_last: today}];
        const requests = [], jobs = [];
        api = async (path, options) => {
          if (path === '/api/checkin/browser/jobs') return {jobs};
          const vendorId = path.split('/')[3];
          requests.push({vendorId, body: JSON.parse(options.body)});
          const job = {id: 'job-' + vendorId, vendor_id: vendorId, date: today, status: 'success'};
          jobs.push(job);
          return job;
        };
        await browserCheckinAll();
        console.log(JSON.stringify(requests));
      })().catch(error => {console.error(error); process.exitCode = 1;});
    ''')
    assert result == [{'vendorId': 'one', 'body': {}}, {'vendorId': 'two', 'body': {}}]


def test_checkbox_hides_supplier_browser_results_in_chrome():
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    from playwright.sync_api import expect
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(channel='chrome', headless=True)
        except Exception as exc:
            pytest.skip('local Chrome is unavailable: ' + type(exc).__name__)
        try:
            page = browser.new_page()
            page.route('**/*', lambda route: route.abort())
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.set_content('''<label><input id="checkinHideDone" type="checkbox"
              onchange="renderCheckinTable()">隐藏已签到</label><div id="checkinSummary"></div>
              <table><tbody id="checkinBody"></tbody></table>''')
            page.add_script_tag(content=_setup())
            page.add_script_tag(content=(ROOT / 'static/browser-checkin.js').read_text())
            page.add_script_tag(content=_renderer())
            page.evaluate('''() => {
              const today = checkinToday();
              window._checkinVendors = [
                {id:'single', name:'Single', keys:[{id:'one', name:'API Key one'}]},
                {id:'pending', name:'Pending', keys:[{id:'two', name:'API Key two'}, {id:'three', name:'API Key three'}]}];
              window._browserCheckinJobs = {
                single: {vendor_id:'single', date:today, status:'success'},
                'pending:two': {vendor_id:'pending', key_id:'two', date:today, status:'done'}};
              renderCheckinTable();
            }''')
            expect(page.locator('[data-vendor-id]')).to_have_count(2)
            expect(page.locator('[data-checkin-key]')).to_have_count(0)
            page.locator('#checkinHideDone').check()
            expect(page.locator('[data-vendor-id="single"]')).to_have_count(0)
            expect(page.locator('[data-vendor-id="pending"]')).to_be_visible()
            page.evaluate('''() => {
              _browserCheckinJobs.pending = {vendor_id:'pending', date:checkinToday(), status:'success'};
              renderCheckinTable();
            }''')
            expect(page.locator('[data-vendor-id]')).to_have_count(0)
            page.locator('#checkinHideDone').uncheck()
            expect(page.locator('[data-vendor-id]')).to_have_count(2)
            expect(page.locator('[data-checkin-key]')).to_have_count(0)
            assert errors == []
        finally:
            browser.close()

"""Isolated Chrome acceptance of supplier tabs and login-account management."""
import isolation  # before application imports
import json
import logging
import threading
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server
from app import app
from core import data, browser_checkin as queue, checkin_accounts as runner


def main():
    data._save_data({'vendors': [dict(id=str(i), name=f'Fixture {i:03}', provider='custom',
        api_url='http://127.0.0.1:1', checkin_url='http://127.0.0.1:1/checkin',
        tags=['even' if i % 2 == 0 else 'odd'], keys=[]) for i in range(1, 62)],
        'settings': {'health_check_enabled': False}, 'backends': {}})
    data.enable_secrets_encryption('browser-fixture-vault')
    runner.launch = lambda ident: None  # UI queue test only; never launches a supplier login.
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}'
    errors = []

    def local(route):
        path = urlsplit(route.request.url).path
        if not route.request.url.startswith(origin + '/'):
            return route.abort()
        if (not path.startswith('/api/') or path in ('/api/vendors/summary', '/api/lang')
                or path.startswith('/api/vendors/') or path.startswith('/api/checkin/browser/jobs')):
            return route.continue_()
        return route.fulfill(json={'onboarding_done': True} if path == '/api/settings' else {})

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel='chrome', headless=True)
            context = browser.new_context()
            page = context.new_page()
            page.route('**/*', local)
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(origin)
            page.evaluate("switchView('vendors')")
            page.wait_for_function("_currentVendor?.id === '1'")
            assert page.evaluate('getRecentVendors()') == []
            rows = page.locator('#vendorList .vendor-item')
            assert rows.count() == 50
            page.locator('#vendorPager button').last.click()
            assert rows.count() == 11
            page.locator('[data-vendor-tab="recent"]').click()
            assert rows.count() == 0  # current selected vendor cannot bypass tab filtering
            page.locator('[data-vendor-tab="recent"]').press('End')
            assert page.locator('[data-vendor-tab="favorites"]').get_attribute('aria-selected') == 'true'
            assert rows.count() == 0
            page.locator('[data-vendor-tab="favorites"]').press('Home')
            assert rows.count() == 50
            for vendor_id in ('3', '2'):
                page.locator(f'#vendorList [data-vendor-id="{vendor_id}"]').click()
                page.wait_for_function('id => _currentVendor?.id === id', arg=vendor_id)
            assert page.evaluate('getRecentVendors()') == ['2', '3']
            page.locator('[data-vendor-tab="recent"]').click()
            assert rows.count() == 0  # opening details is not actual API usage
            data._save_usage_raw([
                {'vendor_id': '3', 'source': 'proxy'},
                {'vendor_id': '3', 'source': 'web_chat'},
                {'vendor_id': '2', 'source': 'opencode'},
                {'vendor_id': '4', 'source': 'health.scheduled'},
            ])
            page.evaluate('async () => { await loadVendors(); }')
            assert rows.evaluate_all('(rows) => rows.map(r => r.dataset.vendorId)') == ['3', '2']
            page.locator('#vendorList [data-vendor-id="3"] .vendor-fav-btn').click()
            assert page.evaluate('getRecentVendors()') == ['2', '3']  # starring isn't selection
            page.locator('[data-vendor-tab="favorites"]').click()
            assert rows.evaluate_all('(rows) => rows.map(r => r.dataset.vendorId)') == ['3']
            page.locator('#vendorSearch').fill('missing')
            assert rows.count() == 0
            page.locator('#vendorSearch').fill('')
            page.evaluate("setTagFilter('even')")
            assert rows.count() == 0
            page.evaluate("setTagFilter('')")
            assert rows.count() == 1
            page.reload()
            page.evaluate("switchView('vendors')")
            page.wait_for_function("_allVendorsData.length === 61")
            assert page.evaluate('getRecentVendors()') == ['2', '3']
            assert page.evaluate('getFavoriteVendors()') == ['3']
            page.evaluate("setVendorTab('favorites')")
            page.locator('#vendorList .vendor-fav-btn').click()
            assert rows.count() == 0
            page.evaluate("async () => { await loadVendors({focusVendorId:'61'}); }")
            assert page.locator('[data-vendor-tab="all"]').get_attribute('aria-selected') == 'true'
            assert rows.first.get_attribute('data-vendor-id') == '61'
            assert page.locator('#detailVendorName').text_content() == 'Fixture 061'
            assert page.evaluate('getRecentVendors()') == ['2', '3']

            page.locator('#checkinAccountsBtn').click()
            page.wait_for_selector('#checkinAccountsModal.open')
            fields = {'Username': 'alice', 'Password': 'ui-fixture-secret',
                      'LoginUrl': 'http://127.0.0.1:1/login', 'UserSelector': '#u',
                      'PassSelector': '#p', 'SubmitSelector': '#submit', 'IdentitySelector': '#identity'}
            for suffix, value in fields.items():
                page.locator('#checkinAccount' + suffix).fill(value)
            page.locator('#checkinAccountForm button[type="submit"]').click()
            account_rows = page.locator('#checkinAccountsList .checkin-account-row')
            account_rows.first.wait_for()
            assert page.locator('#checkinAccountPassword').input_value() == ''
            assert 'ui-fixture-secret' not in page.evaluate('JSON.stringify(_checkinAccountRows)')
            account_rows.first.locator('button').nth(0).click()
            assert page.locator('#checkinAccountUsername').input_value() == 'alice'
            assert page.locator('#checkinAccountPassword').input_value() == ''
            page.locator('#checkinAccountName').fill('Alice label')
            page.locator('#checkinAccountForm button[type="submit"]').click()
            page.wait_for_function("_checkinAccountRows[0]?.name === 'Alice label'")
            assert data.list_checkin_accounts('61')[0]['password'] == 'ui-fixture-secret'
            for suffix, value in dict(fields, Username='bob', Password='ui-bob-secret').items():
                page.locator('#checkinAccount' + suffix).fill(value)
            page.locator('#checkinAccountForm button[type="submit"]').click()
            page.wait_for_function('_checkinAccountRows.length === 2')
            account_rows.first.locator('button').nth(1).click()
            page.wait_for_function("document.querySelector('#checkinAccountsList').textContent.includes('queued')")
            assert account_rows.first.locator('button').nth(0).is_disabled()
            assert account_rows.first.locator('button').nth(3).is_disabled()
            job = next(j for j in queue.jobs() if j['account_id'])
            queue.extension_update(job['id'], {'status': 'done', 'code': 'verified_today'})
            page.evaluate('refreshCheckinAccounts()')
            assert account_rows.first.locator('button').nth(1).is_disabled()
            assert not account_rows.nth(1).locator('button').nth(1).is_disabled()
            assert not data.get_vendor('61').get('checkin_last')
            account_rows.nth(1).locator('button').nth(1).click()
            page.wait_for_function("document.querySelectorAll('.checkin-account-row')[1].textContent.includes('queued')")
            account_rows.nth(1).locator('button').nth(2).click()  # queued cancel, no supplier call
            page.wait_for_function("document.querySelectorAll('.checkin-account-row')[1].textContent.includes('cancelled')")
            page.on('dialog', lambda dialog: dialog.accept())
            account_rows.nth(1).locator('button').last.click()
            page.wait_for_function('_checkinAccountRows.length === 1')
            page.locator('#checkinAccountsModal .btn-close').click()
            assert page.locator('#checkinAccountPassword').input_value() == ''
            browser.close()
        assert not errors, errors
    finally:
        server.shutdown()
        server.server_close()
    print('PASS: supplier tabs and account UI; queued/mocked job results only; external requests blocked')


if __name__ == '__main__':
    main()

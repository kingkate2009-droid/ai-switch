"""Visible, ephemeral browser sessions for supplier username/password logins.

No Chrome profile, cookie jar or password is persisted by this runner. Login
selectors and an identity assertion are explicit: never guess which user is in
the browser, and never let the shared-profile extension execute these jobs.
"""
from pathlib import Path
import asyncio
import threading
import time
from urllib.parse import urljoin, urlsplit
import re

from core import browser_checkin as queue, data


def _origin(url):
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80)


LOGIN_FIELDS = ('url', 'username_selector', 'password_selector', 'submit_selector', 'identity_selector')


def validate_login_config(config, vendor):
    if not isinstance(config, dict) or any(not isinstance(config.get(k), str) or not config[k].strip()
                                           or len(config[k]) > 1000 for k in LOGIN_FIELDS):
        raise ValueError('login_configuration_required')
    site = queue._checkin_site(vendor)
    if not site:
        raise ValueError('invalid_checkin_url')
    login_site = queue._checkin_site(dict(vendor, checkin_url=config['url']))
    if not login_site or _origin(config['url']) != _origin(site[0]):
        raise ValueError('login_must_use_checkin_origin')
    parsed_login = urlsplit(config['url'])
    if parsed_login.query or parsed_login.fragment:
        raise ValueError('login_url_query_or_fragment_not_allowed')
    if _origin(site[0])[0] != 'https' and _origin(site[0])[1] not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('login_requires_https')
    for key in ('username_selector', 'password_selector', 'submit_selector', 'identity_selector'):
        if re.search(r'(?i)url\s*\(|javascript\s*:', config[key]):
            raise ValueError('unsafe_login_selector')
    return {key: config[key].strip() for key in LOGIN_FIELDS}


def launch(ident):
    thread = threading.Thread(target=run, args=(ident,), daemon=True, name='checkin-account')
    thread.start()


def run(ident, *, headless=False, timeout=300):
    asyncio.run(_run(ident, headless=headless, timeout=timeout))


async def _run(ident, *, headless=False, timeout=300):
    # Atomic claim prevents duplicate HTTP starts from opening multiple sessions.
    with data.edit_kv_payload(queue.STORE, {}) as rows:
        row = rows.get(ident)
        if not row or not row.get('account_id') or row['status'] != 'queued' or row.get('cancel_requested'):
            return
        row.update(status='opening', code='opening', heartbeat=time.time())
        vendor_id, account_id = row['vendor_id'], row['account_id']
    clicked = set()
    def update(status, code=None):
        return queue.extension_update(ident, {'status': status, 'code': code or status,
                                               'clicked': bool(clicked)})
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        update('failed', 'browser_dependency_missing')
        return
    try:
        vendor = data.get_vendor(vendor_id)
        account = data.get_checkin_account(vendor_id, account_id)
        if (not account or account.get('_secrets_locked') or account.get('enabled') is False
                or not account.get('password')):
            update('failed', 'account_unavailable')
            return
        config = account.get('login') or {}
        validate_login_config(config, vendor)
        allowed = _origin(config['url'])
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='chrome', headless=headless)
            try:
                context = await browser.new_context(service_workers='block')
                # Same-origin only. In particular no credentials sent to an IdP,
                # redirected origin, cross-origin frame or third-party script.
                async def route_request(route):
                    if _origin(route.request.url) == allowed:
                        # continue_ follows redirects without rerunning routing
                        # for every hop. In particular a 307 login response must
                        # not forward the form body/password to another origin.
                        response = await route.fetch(max_redirects=0, timeout=30000)
                        location = response.headers.get('location')
                        if (300 <= response.status < 400 and location
                                and _origin(urljoin(route.request.url, location)) != allowed):
                            await route.abort()
                        else:
                            await route.fulfill(response=response)
                    else:
                        await route.abort()
                await context.route('**/*', route_request)
                page = await context.new_page()
                async def message(source, message):
                    job = queue.get_job(ident)
                    if not job or job['status'] not in queue.ACTIVE or job.get('cancel_requested'):
                        return {'ok': False}
                    current = data.get_checkin_account(vendor_id, account_id)
                    identity = page.locator(config['identity_selector'])
                    if (source['frame'] != page.main_frame or data.is_read_only()
                            or not data.secrets_unlocked() or not current or current.get('_secrets_locked')
                            or current.get('enabled') is False or current.get('username') != account['username']
                            or current.get('password') != account['password'] or current.get('login') != config
                            or _origin(page.url) != allowed or await identity.count() != 1
                            or not await identity.is_visible()
                            or (await identity.inner_text()).strip() != account['username']):
                        update('failed', 'login_identity_mismatch')
                        return {'ok': False}
                    if message.get('type') == 'AI_SWITCH_CLICKED':
                        key = str(message.get('candidateKey') or '')[:1000]
                        if key in clicked:
                            return {'ok': False}
                        # Persist before dispatch. A crash is interrupted, never replayed.
                        clicked.add(key)
                        update('verifying', 'click_armed')
                    elif message.get('type') == 'AI_SWITCH_RESULT':
                        result = message.get('result') or {}
                        queue.extension_update(ident, dict(result, clicked=bool(clicked)))
                    return {'ok': True}
                await page.expose_binding('__accountCheckinMessage', message)
                await page.add_init_script("""window.chrome={runtime:{
                    onMessage:{addListener(fn){window.__accountCheckinListener=fn;}},
                    sendMessage(message){return window.__accountCheckinMessage(message);}
                }};""")
                await page.goto(config['url'], wait_until='domcontentloaded', timeout=30000)
                submitted = False
                observing = False
                deadline = time.monotonic() + timeout
                script = Path(__file__).resolve().parents[1] / 'browser-extension/site.js'
                while time.monotonic() < deadline:
                    job = queue.get_job(ident)
                    current = data.get_checkin_account(vendor_id, account_id)
                    if not job or job['status'] not in queue.ACTIVE:
                        return
                    if job.get('cancel_requested'):
                        update('cancelled')
                        return
                    if (data.is_read_only() or not data.secrets_unlocked() or not current
                            or current.get('_secrets_locked') or current.get('enabled') is False
                            or current.get('username') != account['username']
                            or current.get('password') != account['password'] or current.get('login') != config):
                        update('failed', 'account_unavailable')
                        return
                    if _origin(page.url) != allowed:
                        update('failed', 'login_origin_changed')
                        return
                    identity = page.locator(config['identity_selector'])
                    verified = (await identity.count() == 1 and await identity.is_visible()
                                and (await identity.inner_text()).strip() == account['username'])
                    if verified:
                        if not observing:
                            await page.goto(vendor['checkin_url'], wait_until='domcontentloaded', timeout=30000)
                            identity = page.locator(config['identity_selector'])
                            await identity.wait_for(state='visible', timeout=10000)
                            if await identity.count() != 1 or (await identity.inner_text()).strip() != account['username']:
                                update('failed', 'login_identity_mismatch')
                                return
                            if _origin(page.url) != allowed:
                                update('failed', 'login_origin_changed')
                                return
                            await page.add_script_tag(path=str(script))
                            await page.evaluate('''id => window.__accountCheckinListener({
                                type:'AI_SWITCH_CHECKIN',id,manualChallenge:true})''', ident)
                            observing = True
                    elif observing:
                        update('failed', 'login_identity_mismatch')
                        return
                    elif not submitted:
                        user = page.locator(config['username_selector'])
                        password = page.locator(config['password_selector'])
                        submit = page.locator(config['submit_selector'])
                        if all([await locator.count() == 1 and await locator.is_visible()
                                for locator in (user, password, submit)]):
                            await user.fill(account['username'])
                            await password.fill(account['password'])
                            submitted = True
                            await submit.click(timeout=5000)
                        update('needs_login', 'login_identity_required')
                    else:
                        update('needs_login', 'login_identity_required')
                    await page.wait_for_timeout(500)
                update('unverified', 'verification_timeout' if clicked else 'login_or_button_timeout')
            finally:
                await browser.close()
    except Exception:
        # Playwright errors can contain form values and URLs: never serialize them.
        update('failed', 'account_browser_error')

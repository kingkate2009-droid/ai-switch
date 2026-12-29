# AI Switch Check-in Bridge

This unpacked Manifest V3 extension opens check-in pages as tabs in the same Chrome window/profile where AI Switch is open. It does not start a separate browser or copy vendor credentials.

Check-ins belong to a supplier's site login, not an API key. This extension uses the browser's existing login for supplier-level tasks; multiple API keys do not create multiple check-in accounts. AI Switch also has a separate **login accounts** entry backed by an isolated Playwright runner (see below): those tasks and passwords are never delivered to this extension. A supplier's saved success is not proof that every login account has checked in. Legacy Key-scoped history is retained, but is not converted into login-account identities or used to infer supplier completion.

## Load in Chrome

1. Open `chrome://extensions` and enable **Developer mode**.
2. Choose **Load unpacked** and select this `browser-extension/` directory.
3. Pin **AI Switch Check-in Bridge** to the toolbar.
4. Keep `http://127.0.0.1:8787/` open and logged in.
5. Click **批量授权签到站点** once in the extension popup. The popup lists unapproved origins found in active vendors' check-in URLs. Chrome asks you to confirm the set in one permission request. Once approved, these sites are remembered and queued tasks run automatically; new sites can be batch-authorized again.

Only exact origins parsed from active vendors' configured check-in URLs are requested; no all-sites wildcard is requested. The extension detects common visible announcement/dialog overlays and tries to close one only when it has a single unambiguous close/acknowledgement control. Otherwise it reports that it is waiting and leaves the page for the user; after the overlay is dismissed, it resumes. Human-verification challenges are never closed. While one is active, the extension waits and does not click check-in controls; it may click a single clearly labeled confirm/recheck control in the challenge once, with a persisted per-action latch, then waits for the challenge to clear before verifying the check-in result. Ambiguous controls are left for the user. After a page first opens, the extension continues inspecting the DOM for 5 seconds before clicking any check-in candidate, giving slow-rendered pages time to finish loading. It matches visible buttons whose labels contain a check-in keyword and clicks every distinct matching candidate once, persisting each candidate's click latch before interaction. It reports only bounded status codes. Explicit visible `今日已领取` / `今天已经领取` messages are treated as today's completed check-in, before any button click. After the server confirms a definite `success`, already-checked-in `done`, or terminal `failed` result was saved, it closes that check-in tab. A page where no supported check-in button appears before the wait expires (`button_timeout`) is also closed as unsupported. Cancelled, login/CAPTCHA-waiting, and other unverified pages stay open. Check the site before retrying an unverified task. Chrome requires this explicit user confirmation; the extension cannot silently grant browser host permissions.

The bridge currently supports AI Switch on `127.0.0.1:8787` or `localhost:8787`.

In AI Switch, use **Edit vendor → Enable browser check-in** to include or exclude a vendor from browser automation. The **Check-in** page can filter by browser support and hide vendors already checked in today, including verified browser results. The manual check-in link remains available when browser automation is disabled.

## Update an unpacked extension

After updating these files, open `chrome://extensions`, click **Reload** on AI Switch Check-in Bridge, and verify version **1.1.12**. Refresh the AI Switch tab. Existing site tabs may still contain the previous content script; cancel any old active task and start a fresh supplier task so the updated script is injected into a new task tab. Reloading the AI Switch page alone does not update Chrome's loaded extension. A visible `今日已领取` result is recorded as already completed without clicking a check-in button. These recognition changes have local mock-page coverage, not a live-site acceptance claim.

### Embedded custom check-in pages (1.1.11)

The observer now includes visible, accessible **same-origin iframes**, including frames loaded after the task starts (bounded to four levels / 32 documents). For example, OmniAI's `/custom/daily-checkin` embeds `/checkin/`, where the `立即签到 · 领取 …` button is rendered. The keyword already matched; the old observer did not inspect the embedded document. The extension does not request new permissions, inject into arbitrary frames, inspect URL tokens, or bypass cross-origin/sandbox isolation. Inaccessible/hidden frames remain untouched.

Result text, announcements, login fields and human challenges are inspected in those same visible documents. Human-verification and login waits still prevent claim clicks. Click latches include a stable frame identity and are persisted before clicking; replacing/reloading the iframe does not automatically re-click the same control. Explicit `今日已签到` / `今日已领取` / `Claimed today` results take precedence over clicks. Calendar legends such as `已签到`, `本月已签到` and `已连续签到 2 天` are not evidence of **today's** completion. No account/Key/history migration is performed.

Regression: `python -m pytest tests/test_checkin_omniai.py tests/test_browser_checkin.py tests/test_checkin_hide_done.py -q`. OmniAI fixtures use synthetic local responses and isolated Chrome, not a real login or real check-in. After reloading the extension, the user must confirm the actual logged-in site result; the update does not itself perform a live check-in or repair any earlier saved history.

### Completed controls (1.1.12)

A visible button, `role="button"`, or button/submit input labeled `已签到`, `已簽到`, or `Checked in` also counts as completed, including disabled controls and leading checkmark icons. Plain calendar legends, yesterday's records, hidden controls and hidden frames do not. Existing click latches and same-origin iframe restrictions remain in place.

For the reported `new.ai.hinswu.top/profile` layout, the daily check-in card contains a nested heading/toggle, an `已签到` badge, and a disabled `已签到` action button. Version **1.1.12** recognizes the disabled action before clicking the heading or any check-in action, reporting `done / verified_today` with `clicked=false`. A sanitized copy of this card is covered by `tests/test_checkin_hinswu.py`, including delayed rendering, same-origin iframe, scroll-container and hidden/yesterday counterexamples. This is local DOM acceptance, not a live logged-in site or saved-result acceptance. If the installed extension still misses this state, reload it and create a fresh task as described above; do not manually submit another check-in to test completion detection.

## Separate username/password accounts (not extension tasks)

1. Install `requirements-browser.txt` and a local Google Chrome. Enable and unlock **secrets encryption** in AI Switch.
2. Open **Login accounts** from supplier details or the check-in list. Add a website username/password and explicitly configure the login URL plus CSS selectors for username, password, submit, and the visible current-username element. The identity element must contain exactly that username; display names or email aliases are not guessed.
3. Start one account. A separate visible Chrome process uses a fresh non-persistent context, logs in and verifies the identity again before check-in. No shared Chrome profile, saved cookies, browser password manager or API key is used. Every run starts logged out; its window closes when the runner finishes.
4. Complete CAPTCHA/MFA manually in that window if required. The isolated runner never clicks verification actions. Unverified/time-out results are not success; inspect the site before retrying. Account results do not mark the supplier or another account complete.

The login/check-in URLs must share an origin; HTTPS is required outside localhost/loopback. Login query strings/fragments are not supported. Cross-origin requests, frames and service workers are blocked; cross-origin identity providers, externally hosted assets and custom extension scripts may therefore require a future adapter. No real supplier login or CAPTCHA/MFA compatibility is claimed from local fixture tests.

Passwords are encrypted at rest and never returned in ordinary API/UI responses. Leave the password empty when editing to retain the stored value. Encryption cannot be disabled while accounts exist. Backup/profile files retain vault ciphertext even when an outer backup password is used: keep the original vault password. Current account imports require that same vault to be enabled and unlocked; foreign-vault imports are explicitly rejected rather than silently losing credentials. Re-enabling encryption with the existing password unlocks it; it does not rotate the vault key.

Account regression: `python -m pytest tests/test_checkin_accounts.py tests/test_checkin_accounts_ui.py -q`. Local Chrome login fixtures test separate cookies/results; the UI fixture uses queued and synthetic results only. Neither submits a real supplier check-in.

# AI Switch Check-in Bridge

This unpacked Manifest V3 extension opens check-in pages as tabs in the same Chrome window/profile where AI Switch is open. It does not start a separate browser or copy vendor credentials.

## Load in Chrome

1. Open `chrome://extensions` and enable **Developer mode**.
2. Choose **Load unpacked** and select this `browser-extension/` directory.
3. Pin **AI Switch Check-in Bridge** to the toolbar.
4. Keep `http://127.0.0.1:8787/` open and logged in.
5. Click **批量授权签到站点** once in the extension popup. The popup lists unapproved origins found in active vendors' check-in URLs. Chrome asks you to confirm the set in one permission request. Once approved, these sites are remembered and queued tasks run automatically; new sites can be batch-authorized again.

Only exact origins parsed from active vendors' configured check-in URLs are requested; no all-sites wildcard is requested. The extension detects common visible announcement/dialog overlays and tries to close one only when it has a single unambiguous close/acknowledgement control. Otherwise it reports that it is waiting and leaves the page for the user; after the overlay is dismissed, it resumes. Human-verification challenges are never closed. While one is active, the extension waits and does not click check-in controls; it may click a single clearly labeled confirm/recheck control in the challenge once, with a persisted per-action latch, then waits for the challenge to clear before verifying the check-in result. Ambiguous controls are left for the user. After a page first opens, the extension continues inspecting the DOM for 5 seconds before clicking any check-in candidate, giving slow-rendered pages time to finish loading. It matches visible buttons whose labels contain a check-in keyword and clicks every distinct matching candidate once, persisting each candidate's click latch before interaction. It reports only bounded status codes. After the server confirms a definite `success`, already-checked-in `done`, or terminal `failed` result was saved, it closes that check-in tab. A page where no supported check-in button appears before the wait expires (`button_timeout`) is also closed as unsupported. Cancelled, login/CAPTCHA-waiting, and other unverified pages stay open. Check the site before retrying an unverified task. Chrome requires this explicit user confirmation; the extension cannot silently grant browser host permissions.

The bridge currently supports AI Switch on `127.0.0.1:8787` or `localhost:8787`.

In AI Switch, use **Edit vendor → Enable browser check-in** to include or exclude a vendor from browser automation. The **Check-in** page can filter by browser support and hide vendors already checked in today, including verified browser results. The manual check-in link remains available when browser automation is disabled.

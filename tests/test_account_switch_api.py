"""End-to-end account switching through the HTTP API.

This is the "换号器" integration test: it drives the real Flask app against a
throwaway ``HOME`` seeded with synthetic tool credentials, imports an account,
switches to it, and asserts the tool's on-disk credential was actually
rewritten (with a backup).

Nothing here touches the developer's real logins or AI Switch database.

Run standalone:  python3 tests/test_account_switch_api.py
Or with pytest:  pytest tests/test_account_switch_api.py
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from isolation import HOME as _TMP_HOME
os.environ["HOME"] = _TMP_HOME
os.environ["USERPROFILE"] = _TMP_HOME
os.environ["AI_SWITCH_NO_SCHEDULER"] = "1"
os.environ["AI_SWITCH_OPEN_BROWSER"] = "0"
os.environ["AI_SWITCH_NO_BROWSER"] = "1"
os.environ.pop("AI_SWITCH_ACCESS_TOKEN", None)
os.environ.pop("AI_SWITCH_REQUIRE_AUTH", None)
os.environ.pop("CODEX_HOME", None)

_HOME = Path(_TMP_HOME)


def _seed_codex() -> Path:
    path = _HOME / ".codex" / "auth.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "OPENAI_API_KEY": None,
        "tokens": {
            "access_token": "LOCAL-OLD",
            "refresh_token": "LOCAL-OLD-REF",
            "id_token": "",
            "account_id": "local-acct",
        },
        "last_refresh": "2024-01-01T00:00:00Z",
    }), encoding="utf-8")
    return path


_CODEX_AUTH = _HOME / ".codex" / "auth.json"

import pytest


@pytest.fixture(autouse=True)
def local_codex_login():
    _seed_codex()

from app import app  # noqa: E402
import core.data as _core_data  # noqa: E402

if not str(_core_data.DATA_DIR).startswith(_TMP_HOME):
    raise RuntimeError(
        "switch API test data isolation failed: core.data.DATA_DIR="
        f"{_core_data.DATA_DIR} is outside the throwaway HOME {_TMP_HOME}"
    )


def _client():
    app.config["TESTING"] = True
    return app.test_client()


def _import_codex_account(**fields) -> str:
    body = {"provider": "codex", "access_token": "NEW-ACC", "refresh_token": "NEW-REF"}
    body.update(fields)
    resp = _client().post("/api/accounts/import", json={"entries": [body]})
    assert resp.status_code == 200, resp.status_code
    listed = _client().get("/api/accounts").get_json()
    # Pick the newest codex account.
    codex = [a for a in listed["accounts"] if a["provider"] == "codex"]
    assert codex, listed
    return str(codex[-1]["id"])


# ── tests ──────────────────────────────────────────────────────────

def test_accounts_meta_exposes_switch_capability():
    resp = _client().get("/api/accounts")
    assert resp.status_code == 200
    body = resp.get_json()
    providers = {p["provider"]: p for p in body["providers"]}
    assert "codex" in providers, providers
    assert providers["codex"]["supports_switch"] is True, providers["codex"]
    assert "installed" in providers["codex"]
    assert body["pool"]["eligible"] == 0
    assert body["pool"]["blocked"] == 0


def test_account_pool_endpoint_is_secret_free():
    account_id = _import_codex_account(email="pool@example.test")
    resp = _client().get("/api/accounts/pool?provider=codex")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["eligible"] == 1
    assert body["accounts"][0]["id"] == account_id
    assert "access_token" not in str(body)
    assert "NEW-ACC" not in str(body)


def test_account_pool_plan_is_read_only_and_secret_free(monkeypatch):
    current_id = _import_codex_account(
        email="plan-current@example.test",
        account_id="plan-current",
        quota={"status": "supported", "windows": {}},
    )
    other_id = _import_codex_account(
        email="plan-other@example.test",
        account_id="plan-other",
        access_token="NEW-ACC-OTHER",
        refresh_token="NEW-REF-OTHER",
        quota={
            "status": "supported",
            "windows": {"fiveHour": {"supported": True, "remaining": 80}},
        },
    )
    from core.accounts import list_accounts

    def unexpected_action(*args, **kwargs):
        pytest.fail("selection plan must not refresh, switch, write accounts, or request an upstream")

    for target in (
        "core.account_pool.refresh_and_store_singleflight",
        "core.account_quota.refresh_and_store",
        "core.account_oauth.ensure_fresh_token",
        "core.account_adapters.switch",
        "core.accounts._save",
        "requests.sessions.Session.request",
    ):
        monkeypatch.setattr(target, unexpected_action)
    client = _client()
    assert client.post("/api/settings", json={"read_only": True}).status_code == 200
    before_accounts = list_accounts()
    before_credential = _CODEX_AUTH.read_bytes()
    try:
        resp = client.get(f"/api/accounts/pool/plan?provider=openai&current_account_id={current_id}")
    finally:
        client.post("/api/settings", json={"read_only": False})
    assert list_accounts() == before_accounts
    assert _CODEX_AUTH.read_bytes() == before_credential
    assert not _CODEX_AUTH.with_name(_CODEX_AUTH.name + ".ai-switch.bak").exists()
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["format"] == "ai-switch-account-selection-plan"
    assert body["provider"] == "codex"
    assert body["selected"]["id"] == current_id
    assert body["candidates"][0]["id"] == other_id
    assert body["dispatch_ready"] is False
    assert body["will_change_account"] is False
    assert "NEW-ACC" not in str(body)


def test_account_pool_plan_requires_provider():
    resp = _client().get("/api/accounts/pool/plan?current_account_id=1")
    assert resp.status_code == 400
    assert resp.get_json() == {"error": "provider is required", "dispatch_ready": False}


def test_account_rotation_plan_is_read_only_and_secret_free(monkeypatch):
    current_id = _import_codex_account(
        email="rotation-current@example.test",
        account_id="rotation-current",
        access_token="ROTATION-ACC-CURRENT",
        refresh_token="",
        quota={"status": "supported", "windows": {"fiveHour": {"supported": True, "remaining": 0}}},
    )
    next_id = _import_codex_account(
        email="rotation-next@example.test",
        account_id="rotation-next",
        access_token="ROTATION-ACC-NEXT",
        refresh_token="ROTATION-REF-NEXT",
        quota={"status": "supported", "windows": {"fiveHour": {"supported": True, "remaining": 80}}},
    )
    def unexpected_action(*args, **kwargs):
        pytest.fail("rotation plan must not refresh, switch, persist, or call upstream")

    for target in (
        "core.account_pool.refresh_and_store_singleflight",
        "core.account_quota.refresh_and_store",
        "core.account_oauth.ensure_fresh_token",
        "core.account_adapters.switch",
        "core.accounts._save",
        "requests.sessions.Session.request",
    ):
        monkeypatch.setattr(target, unexpected_action)
    client = _client()
    assert client.post("/api/settings", json={"read_only": True}).status_code == 200
    from core.accounts import list_accounts
    from core.data import load_kv_payload
    before_accounts = list_accounts()
    before_document = load_kv_payload("document")
    before_credential = _CODEX_AUTH.read_bytes()
    try:
        response = client.post("/api/accounts/pool/rotation-plan", json={
            "provider": "openai",
            "current_account_id": current_id,
            "enabled": False,
            "cooldown_seconds": 300,
            "max_switches_per_hour": 3,
            "switch_history": [],
        })
        assert list_accounts() == before_accounts
        assert load_kv_payload("document") == before_document
        assert _CODEX_AUTH.read_bytes() == before_credential
    finally:
        client.post("/api/settings", json={"read_only": False})
    assert response.status_code == 200
    body = response.get_json()
    assert body["selection"]["selected"]["id"] == next_id
    assert body["rotation"]["reason"] == "auto_rotation_disabled"
    assert body["dispatch_ready"] is False
    assert "ROTATION-ACC" not in str(body)


def test_account_rotation_plan_validates_input():
    client = _client()
    response = client.post("/api/accounts/pool/rotation-plan", json={"provider": "codex", "enabled": "yes"})
    assert response.status_code == 400
    assert "enabled must be a boolean" in response.get_json()["error"]


@pytest.mark.parametrize("body", [
    [], {}, {"provider": "codex", "switch_history": {}},
    {"provider": "codex", "cooldown_seconds": False},
    {"provider": "codex", "history_source": "other"},
    {"provider": "codex", "history_source": "persisted", "switch_history": []},
    {"provider": "unknown-provider", "history_source": "persisted"},
])
def test_account_rotation_plan_rejects_malformed_requests(body):
    response = _client().post("/api/accounts/pool/rotation-plan", json=body)
    assert response.status_code == 400
    assert response.get_json()["dispatch_ready"] is False


def test_account_rotation_plan_applies_cooldown_and_authentication(monkeypatch):
    from types import SimpleNamespace

    import app as app_module
    import core.account_rotation as rotation
    from core.accounts import add_account

    now = 1_700_000_000
    monkeypatch.setattr(rotation, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(app_module, "_get_access_token", lambda: "local-plan-token")
    next_id = add_account({
        "provider": "codex", "email": "auth-plan@example.test", "access_token": "plan-secret",
    })["account"]["id"]
    body = {
        "provider": "openai", "current_account_id": "missing", "enabled": True,
        "switch_history": [{
            "provider": "codex", "at": now - 10, "from_account_id": "a", "to_account_id": "b",
        }],
    }
    client = _client()
    assert client.post("/api/accounts/pool/rotation-plan", json=body).status_code == 401
    result = client.post(
        "/api/accounts/pool/rotation-plan", json=body,
        headers={"X-AI-Switch-Token": "local-plan-token"},
    )
    assert result.status_code == 200
    plan_body = result.get_json()
    assert plan_body["selection"]["selected"]["id"] == next_id
    assert plan_body["rotation"]["reason"] == "cooldown_active"
    assert plan_body["rotation"]["retry_after_seconds"] == 290
    assert plan_body["rotation"]["switch_allowed"] is False
    assert "plan-secret" not in str(plan_body)


def test_rotation_preview_can_use_persisted_history_without_side_effects(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    import app as app_module
    from core import account_rotation_history as history

    now = 1_700_000_000
    monkeypatch.setattr(history, "time", SimpleNamespace(time=lambda: now))
    next_id = _import_codex_account()
    event_id = uuid4()
    history.record_completed_rotation(
        event_id=event_id, provider="codex", completed_at=now - 10,
        from_account_id="10", to_account_id="11",
    )
    before = history.read_rotation_history("codex")
    before_credential = _CODEX_AUTH.read_bytes()
    client = _client()
    assert client.post("/api/settings", json={"read_only": True}).status_code == 200
    monkeypatch.setattr(app_module, "_get_access_token", lambda: "local-plan-token")
    headers = {"X-AI-Switch-Token": "local-plan-token"}

    def unexpected(*args, **kwargs):
        pytest.fail("persisted preview must not write history, switch, refresh or dispatch")

    for target in (
        "core.account_rotation_history.record_completed_rotation", "core.account_adapters.switch",
        "core.account_oauth.ensure_fresh_token", "core.gateway.dispatch", "requests.sessions.Session.request",
    ):
        monkeypatch.setattr(target, unexpected)
    url = "/api/accounts/pool/rotation-plan"
    body = {"provider": "openai", "current_account_id": "missing", "enabled": True}
    persisted = {**body, "history_source": "persisted", "max_switches_per_hour": 1}
    try:
        assert client.post(url, json=persisted).status_code == 401
        simulated = client.post(url, json=body, headers=headers).get_json()
        result = client.post(url, json=persisted, headers=headers)
    finally:
        client.post("/api/settings", json={"read_only": False}, headers=headers)
    assert result.status_code == 200
    assert simulated["rotation"]["switch_allowed"] is True
    assert "history_source" not in simulated
    plan = result.get_json()
    assert plan["history_source"] == "persisted"
    assert plan["selection"]["selected"]["id"] == next_id
    assert plan["rotation"]["reason"] == "cooldown_active"
    assert plan["rotation"]["switches_last_hour"] == 1
    assert plan["rotation"]["retry_after_seconds"] == 3590
    assert plan["dispatch_ready"] is False
    assert event_id.hex not in result.get_data(as_text=True)
    assert "NEW-ACC" not in result.get_data(as_text=True)
    assert history.read_rotation_history("codex") == before
    assert _CODEX_AUTH.read_bytes() == before_credential


def test_persisted_rotation_preview_fails_closed_when_history_unavailable(monkeypatch):
    from core import account_rotation_history as history

    def unavailable(provider):
        raise history.RotationHistoryUnavailable("internal-only path")

    monkeypatch.setattr(history, "read_rotation_history", unavailable)
    client = _client()
    url = "/api/accounts/pool/rotation-plan"
    result = client.post(url, json={"provider": "codex", "history_source": "persisted"})
    assert result.status_code == 503
    assert result.get_json() == {"error": "rotation_history_unavailable", "dispatch_ready": False}
    assert client.post(url, json={"provider": "codex"}).status_code == 200


@pytest.mark.parametrize("path,method", [
    ("/api/accounts/pool/plan?provider=codex", "get"),
    ("/api/accounts/pool/rotation-plan", "post"),
])
def test_account_plans_do_not_migrate_legacy_accounts(tmp_path, monkeypatch, path, method):
    from core import accounts
    from core.data import load_kv_payload

    legacy_path = tmp_path / "accounts.json"
    legacy_path.write_text(json.dumps({"accounts": [{
        "id": "legacy", "provider": "codex", "access_token": "legacy-secret", "status": "active",
    }]}), encoding="utf-8")
    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", legacy_path)
    assert load_kv_payload("accounts") is None
    before = legacy_path.read_bytes()

    def unexpected_migration(*args, **kwargs):
        pytest.fail("account plans must not migrate or write legacy accounts")

    monkeypatch.setattr(accounts, "save_kv_payload", unexpected_migration)
    if method == "get":
        response = _client().get(path)
    else:
        response = _client().post(path, json={"provider": "codex"})
    assert response.status_code == 200
    result = response.get_json()
    selection = result if method == "get" else result["selection"]
    assert selection["selected"]["id"] == "legacy"
    assert "legacy-secret" not in str(result)
    assert load_kv_payload("accounts") is None
    assert legacy_path.read_bytes() == before


def test_single_account_quota_endpoint_uses_pool_refresh(monkeypatch):
    account_id = _import_codex_account(email="quota-endpoint@example.test")
    calls = []

    def refresh(ident):
        calls.append(str(ident))
        return {"status": "supported", "windows": {}}

    monkeypatch.setattr("core.account_pool.refresh_and_store_singleflight", refresh)
    resp = _client().post(f"/api/accounts/{account_id}/quota")
    assert resp.status_code == 200
    assert resp.get_json()["quota"]["status"] == "supported"
    assert calls == [account_id]


def test_accounts_view_redacts_quota_diagnostics():
    account_id = _import_codex_account(
        email="quota-diagnostic@example.test",
        quota={
            "status": "error",
            "lastError": "Bearer VIEW-SECRET access_token=ALSO-SECRET HTTP 401",
            "providerMessage": "refresh_token=PROVIDER-SECRET",
            "windows": {"fiveHour": {"message": "id_token=WINDOW-SECRET"}},
        },
    )
    body = _client().get("/api/accounts").get_json()
    row = next(item for item in body["accounts"] if str(item["id"]) == account_id)
    serialized = str(row["quota"])
    assert "VIEW-SECRET" not in serialized
    assert "ALSO-SECRET" not in serialized
    assert "PROVIDER-SECRET" not in serialized
    assert "WINDOW-SECRET" not in serialized
    assert row["quota"]["lastError"] == "Bearer [redacted] access_token=[redacted] HTTP 401"


def test_account_quota_browser_rechecks_local_snapshot_without_probing(monkeypatch):
    from types import SimpleNamespace
    from core import account_pool
    playwright = pytest.importorskip('playwright.sync_api')
    now = 1_800_000_000
    monkeypatch.setattr(account_pool, 'time', SimpleNamespace(time=lambda: now))
    windows = {'fiveHour': dict(supported=True, remaining=0, resetAt=now + 60),
               'sevenDay': dict(supported=True, remaining=0, resetAt=now + 120)}
    _import_codex_account(email='dual@example.test', account_id='dual',
                          quota={'status': 'supported', 'windows': windows})
    _import_codex_account(email='tiny@example.test', account_id='tiny', access_token='tiny-test', refresh_token='tiny-ref',
                          quota={'status': 'supported', 'windows': {
                              'fiveHour': dict(supported=True, remaining=.25),
                              'sevenDay': dict(supported=True, remaining=.001)}})
    client = _client()
    assert client.get('/api/accounts').get_json()['pool']['blocked'] == 1
    requests = []
    errors = []
    origin = 'http://127.0.0.1:18787'

    def route(r):
        if not r.request.url.startswith(origin + '/'):
            return r.abort()
        path = r.request.url[len(origin):]
        if path.startswith('/api/accounts'):
            requests.append((r.request.method, path))
        if r.request.method != 'GET':
            return r.abort()
        result = client.get(path, headers={'Accept-Language': 'en'})
        r.fulfill(status=result.status_code, content_type=result.content_type, body=result.data)
        result.close()

    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(channel='chrome', headless=True)
        page = browser.new_page(locale='en-US', timezone_id='UTC')
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.set_default_timeout(8000)
        page.clock.install()
        page.route('**/*', route)
        page.add_init_script("localStorage.setItem('aiswitch_onboarding_skip','1')")
        page.goto(origin + '/#accounts')
        page.locator('#accountsBody tr td:nth-child(4)').first.wait_for()
        assert not errors
        cells = page.locator('#accountsBody tr')
        dual = cells.filter(has_text='dual@example.test').locator('td').nth(3)
        tiny = cells.filter(has_text='tiny@example.test').locator('td').nth(3)
        assert '0.25% / <0.01%' in tiny.inner_text()
        assert '0% / 0%' in dual.inner_text() and 'Estimated recovery' in dual.inner_text()
        now += 60
        page.clock.fast_forward(61000)
        dual.get_by_text('Window ended, balance unknown / 0%', exact=True).wait_for()
        assert 'Quota exhausted' in dual.inner_text()
        now += 60
        page.clock.fast_forward(61000)
        dual.get_by_text('Window ended, balance unknown / Window ended, balance unknown', exact=True).wait_for()
        assert 'Quota exhausted' not in dual.inner_text() and 'Estimated recovery' not in dual.inner_text()
        assert page.locator('#accountsStats .stat-value').all_inner_texts()[-2:] == ['2', '0']
        assert requests == [('GET', '/api/accounts')] * 3
        page.route('**/api/accounts', lambda r: r.abort(), times=1)
        page.evaluate('refreshAccounts()')
        assert 'Could not load accounts' in page.locator('#accountsBody').inner_text()
        assert not page.locator('#accountsStats .stat-value').count()
        assert not page.locator('#accountsTypeBar .account-tab').count()
        assert not errors
        browser.close()


def test_account_providers_driven_by_registry():
    """The provider list must come from the adapter registry, not a hard-coded tuple."""
    body = _client().get("/api/accounts").get_json()
    ids = {p["provider"] for p in body["providers"]}
    from core.account_adapters import providers as registry_providers

    assert ids == set(registry_providers()), (ids, registry_providers())


def test_detect_reports_local_codex_login():
    resp = _client().post("/api/accounts/detect", json={})
    assert resp.status_code == 200, resp.status_code
    detected = resp.get_json()["detected"]
    assert "codex" in detected
    assert detected["codex"]["installed"] is True, detected["codex"]
    assert detected["codex"]["logged_in"] is True, detected["codex"]


def test_import_then_activate_rewrites_credential_with_backup():
    from core.account_rotation_history import read_rotation_history

    account_id = _import_codex_account(account_id="imported-acct")
    before = json.loads(_CODEX_AUTH.read_text(encoding="utf-8"))
    assert before["tokens"]["access_token"] == "LOCAL-OLD"

    resp = _client().post(f"/api/accounts/{account_id}/activate")
    assert resp.status_code == 200, (resp.status_code, resp.get_data(as_text=True))
    payload = resp.get_json()
    assert payload["ok"] is True, payload

    after = json.loads(_CODEX_AUTH.read_text(encoding="utf-8"))
    assert after["tokens"]["access_token"] == "NEW-ACC", after
    assert after["tokens"]["account_id"] == "imported-acct", after
    assert after["OPENAI_API_KEY"] is None, after

    backup = _CODEX_AUTH.with_name(_CODEX_AUTH.name + ".ai-switch.bak")
    assert backup.exists(), "activate must leave a backup of the previous credential"
    assert json.loads(backup.read_text(encoding="utf-8"))["tokens"]["access_token"] == "LOCAL-OLD"
    assert read_rotation_history("codex")[0] == []


def test_activate_missing_account_is_404():
    resp = _client().post("/api/accounts/999999/activate")
    assert resp.status_code == 404, resp.status_code


def test_activate_blocked_in_read_only_mode():
    c = _client()
    account_id = _import_codex_account(access_token="RO-ACC")
    assert c.post("/api/settings", json={"read_only": True}).status_code == 200
    try:
        resp = c.post(f"/api/accounts/{account_id}/activate")
        assert resp.status_code == 403, (resp.status_code, resp.get_data(as_text=True))
        assert resp.get_json().get("read_only") is True
        # The credential must be untouched while read-only.
        assert json.loads(_CODEX_AUTH.read_text(encoding="utf-8"))["tokens"]["access_token"] != "RO-ACC"
    finally:
        c.post("/api/settings", json={"read_only": False})


TESTS = (
    test_accounts_meta_exposes_switch_capability,
    test_account_providers_driven_by_registry,
    test_detect_reports_local_codex_login,
    test_import_then_activate_rewrites_credential_with_backup,
    test_activate_missing_account_is_404,
    test_activate_blocked_in_read_only_mode,
)


if __name__ == "__main__":
    _seed_codex()
    failures = 0
    for fn in TESTS:
        try:
            fn()
            print(f"PASS  {fn.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL  {fn.__name__}\n      {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(TESTS) - failures}/{len(TESTS)} passed")
    shutil.rmtree(_TMP_HOME, ignore_errors=True)
    sys.exit(1 if failures else 0)

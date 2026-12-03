"""OAuth lifecycle tests use only isolated storage and mocked token responses."""
import concurrent.futures
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import threading
import time

import pytest
import requests

from core import account_oauth
from core import accounts


@pytest.fixture(autouse=True)
def isolated_oauth_sessions(monkeypatch):
    monkeypatch.setattr(account_oauth, "_sessions", {})
    monkeypatch.setattr(account_oauth, "_servers", {})
    monkeypatch.setattr(account_oauth, "_token_refresh_flights", {})


def submit_waiters(monkeypatch, executor, account, count):
    """Wait until all submitted callers join the existing flight, without sleeps."""
    flight = account_oauth._token_refresh_flights[(account["provider"], account["id"])]
    original_wait = flight["event"].wait
    ready = threading.Event()
    lock = threading.Lock()
    arrived = 0

    def observed_wait(*args, **kwargs):
        nonlocal arrived
        with lock:
            arrived += 1
            if arrived == count:
                ready.set()
        return original_wait(*args, **kwargs)

    monkeypatch.setattr(flight["event"], "wait", observed_wait)
    jobs = [executor.submit(account_oauth.ensure_fresh_token, dict(account)) for _ in range(count)]
    assert ready.wait(2)
    return jobs


def add_expired_account(**overrides):
    fields = {
        "provider": "codex",
        "email": "oauth-test@example.test",
        "access_token": "OLD-ACCESS-SENTINEL",
        "refresh_token": "OLD-REFRESH-SENTINEL",
        "expires_at": 1,
    }
    fields.update(overrides)
    return accounts.add_account(fields)["account"]


def refreshed_payload(**overrides):
    payload = {
        "access_token": "NEW-ACCESS-SENTINEL",
        "refresh_token": "NEW-REFRESH-SENTINEL",
        "id_token": "NEW-ID-SENTINEL",
        "expires_at": 4_000_000_000_000,
    }
    payload.update(overrides)
    return payload


def test_concurrent_ensure_fresh_token_calls_share_one_refresh(monkeypatch):
    account = add_expired_account()
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def refresh(provider, token):
        calls.append((provider, token))
        entered.set()
        assert release.wait(3)
        return refreshed_payload()

    monkeypatch.setattr(account_oauth, "refresh_tokens", refresh)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        jobs = [executor.submit(account_oauth.ensure_fresh_token, dict(account))]
        assert entered.wait(2)
        jobs += submit_waiters(monkeypatch, executor, account, 7)
        release.set()
        results = [job.result(timeout=3) for job in jobs]

    assert calls == [("codex", "OLD-REFRESH-SENTINEL")]
    assert all(row and row["access_token"] == "NEW-ACCESS-SENTINEL" for row in results)
    stored = accounts.get_account(account["id"])
    assert stored["refresh_token"] == "NEW-REFRESH-SENTINEL"
    assert stored["last_error"] == ""
    assert stored["last_refresh_at"]


def test_cross_process_ensure_fresh_token_uses_one_mock_refresh(tmp_path):
    account = add_expired_account(email="cross-process@example.test")
    counter = tmp_path / "refresh-count.db"
    ready_dir = tmp_path / "ready"
    ready_dir.mkdir()
    script = r'''
import json
import os
from pathlib import Path
import sqlite3
import time

from core import account_oauth, accounts

ready = Path(os.environ["READY_DIR"]) / str(os.getpid())
ready.write_text("ready", encoding="utf-8")
deadline = time.monotonic() + 10
while len(list(Path(os.environ["READY_DIR"]).iterdir())) < 2:
    if time.monotonic() >= deadline:
        raise SystemExit("workers did not rendezvous")
    time.sleep(0.01)

counter = Path(os.environ["COUNTER"])
entered = Path(os.environ["ENTERED"])
release = Path(os.environ["RELEASE"])
contender_dir = Path(os.environ["CONTENDER_DIR"])
contender_dir.mkdir(exist_ok=True)
account_oauth._REFRESH_LEASE_TTL = 0.6
account_oauth._REFRESH_LEASE_HEARTBEAT = 0.15
from core import data as storage
real_acquire = storage.acquire_account_refresh_lease
def tracked_acquire(*args, **kwargs):
    claimed = real_acquire(*args, **kwargs)
    if not claimed:
        (contender_dir / str(os.getpid())).write_text("waiting", encoding="utf-8")
    return claimed
storage.acquire_account_refresh_lease = tracked_acquire

def mocked_refresh(provider, refresh_token):
    conn = sqlite3.connect(str(counter), timeout=5, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS calls (count INTEGER NOT NULL)")
        conn.execute("INSERT INTO calls(count) VALUES(1)" if not conn.execute("SELECT 1 FROM calls LIMIT 1").fetchone()
                     else "UPDATE calls SET count=count+1")
        conn.commit()
    finally:
        conn.close()
    entered.write_text("entered", encoding="utf-8")
    deadline = time.monotonic() + 8
    while not release.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("test release timed out")
        time.sleep(0.01)
    return {
        "access_token": "CROSS-PROCESS-NEW-ACCESS",
        "refresh_token": "CROSS-PROCESS-NEW-REFRESH",
        "expires_at": 4_000_000_000_000,
    }

account_oauth.refresh_tokens = mocked_refresh
result = account_oauth.ensure_fresh_token(accounts.get_account(os.environ["ACCOUNT_ID"]))
print(json.dumps({"access_token": result["access_token"], "refresh_token": result["refresh_token"]}))
'''
    env = os.environ.copy()
    env.update({
        "ACCOUNT_ID": str(account["id"]),
        "COUNTER": str(counter),
        "READY_DIR": str(ready_dir),
        "ENTERED": str(tmp_path / "refresh-entered"),
        "RELEASE": str(tmp_path / "refresh-release"),
        "CONTENDER_DIR": str(tmp_path / "contenders"),
        "AI_SWITCH_NO_SCHEDULER": "1",
        "AI_SWITCH_OPEN_BROWSER": "0",
        "AI_SWITCH_NO_BROWSER": "1",
    })
    repo_root = Path(__file__).resolve().parents[1]
    workers = [
        subprocess.Popen(
            [sys.executable, "-c", script], cwd=str(repo_root), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(2)
    ]
    wait_deadline = time.monotonic() + 8
    while not (tmp_path / "refresh-entered").exists():
        if time.monotonic() >= wait_deadline:
            for worker in workers:
                worker.kill()
            pytest.fail("mock refresh was not entered")
        time.sleep(0.01)
    contender_dir = tmp_path / "contenders"
    contender_deadline = time.monotonic() + 5
    while not list(contender_dir.glob("*")):
        if time.monotonic() >= contender_deadline:
            for worker in workers:
                worker.kill()
            pytest.fail("second process did not contend for the refresh lease")
        time.sleep(0.01)
    # Keep the mock request in flight beyond several lease periods to verify
    # heartbeat renewal prevents a second process from taking over.
    time.sleep(1.35)
    from core import data as storage
    conn = storage._sqlite_connection()
    try:
        lease_rows = conn.execute(
            "SELECT lease_key, owner, expires_at FROM account_refresh_leases"
        ).fetchall()
    finally:
        conn.close()
    (tmp_path / "refresh-release").write_text("release", encoding="utf-8")
    assert len(lease_rows) == 1
    assert lease_rows[0][0] == account_oauth._refresh_lease_key("codex", account["id"])
    serialized_lease = json.dumps(lease_rows)
    assert "OLD-ACCESS-SENTINEL" not in serialized_lease
    assert "OLD-REFRESH-SENTINEL" not in serialized_lease
    results = [worker.communicate(timeout=15) for worker in workers]
    assert all(worker.returncode == 0 for worker in workers), results
    payloads = [json.loads(stdout.strip().splitlines()[-1]) for stdout, _ in results]
    assert payloads == [
        {"access_token": "CROSS-PROCESS-NEW-ACCESS", "refresh_token": "CROSS-PROCESS-NEW-REFRESH"},
        {"access_token": "CROSS-PROCESS-NEW-ACCESS", "refresh_token": "CROSS-PROCESS-NEW-REFRESH"},
    ]
    conn = __import__("sqlite3").connect(str(counter))
    try:
        assert conn.execute("SELECT count FROM calls").fetchone() == (1,)
    finally:
        conn.close()
    stored = accounts.get_account(account["id"])
    assert stored["access_token"] == "CROSS-PROCESS-NEW-ACCESS"
    assert stored["refresh_token"] == "CROSS-PROCESS-NEW-REFRESH"


def test_sequential_stale_account_uses_current_persisted_token_without_refresh(monkeypatch):
    account = add_expired_account()
    monkeypatch.setattr(account_oauth, "refresh_tokens", lambda *_: refreshed_payload())
    refreshed = account_oauth.ensure_fresh_token(dict(account))
    assert refreshed["access_token"] == "NEW-ACCESS-SENTINEL"

    def unexpected_refresh(*args):
        pytest.fail("the still-valid persisted token must not be refreshed again")

    monkeypatch.setattr(account_oauth, "refresh_tokens", unexpected_refresh)
    result = account_oauth.ensure_fresh_token(dict(account))
    assert result["access_token"] == "NEW-ACCESS-SENTINEL"


def test_refresh_failure_is_persisted_redacted_and_shared(monkeypatch):
    account = add_expired_account()
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def refresh(provider, token):
        calls.append(token)
        entered.set()
        assert release.wait(3)
        raise RuntimeError(f"invalid_grant refresh_token={token}")

    monkeypatch.setattr(account_oauth, "refresh_tokens", refresh)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        jobs = [executor.submit(account_oauth.ensure_fresh_token, dict(account))]
        assert entered.wait(2)
        jobs += submit_waiters(monkeypatch, executor, account, 3)
        release.set()
        errors = []
        for job in jobs:
            with pytest.raises(RuntimeError) as exc:
                job.result(timeout=3)
            errors.append(str(exc.value))

    assert calls == ["OLD-REFRESH-SENTINEL"]
    assert len(set(errors)) == 1
    assert "OLD-REFRESH-SENTINEL" not in errors[0]
    assert accounts.get_account(account["id"])["last_error"] == errors[0]
    assert not account_oauth._token_refresh_flights
    monkeypatch.setattr(account_oauth, "refresh_tokens", lambda *_: refreshed_payload())
    assert account_oauth.ensure_fresh_token(account)["last_error"] == ""


def test_refresh_http_failure_never_persists_raw_response_body(monkeypatch):
    class Response:
        status_code = 400
        text = "refresh_token=RAW-SECRET-SENTINEL"

        @staticmethod
        def json():
            return {"error": "invalid_grant", "error_description": "refresh_token=RAW-SECRET-SENTINEL"}

    class Session:
        @staticmethod
        def post(*args, **kwargs):
            return Response()

    monkeypatch.setattr(account_oauth, "_session", lambda: nullcontext(Session()))
    with pytest.raises(RuntimeError) as exc:
        account_oauth.refresh_tokens("codex", "RAW-SECRET-SENTINEL")
    assert str(exc.value) == "刷新令牌失败 HTTP 400 (invalid_grant)"
    assert "RAW-SECRET-SENTINEL" not in str(exc.value)


def test_refresh_transport_failure_has_safe_diagnostic(monkeypatch):
    class Session:
        @staticmethod
        def post(*args, **kwargs):
            raise requests.ConnectionError("refresh_token=NETWORK-SECRET-SENTINEL")

    monkeypatch.setattr(account_oauth, "_session", lambda: nullcontext(Session()))
    with pytest.raises(RuntimeError, match="刷新令牌失败：网络请求异常") as exc:
        account_oauth.refresh_tokens("codex", "NETWORK-SECRET-SENTINEL")
    assert "NETWORK-SECRET-SENTINEL" not in str(exc.value)


def test_refresh_token_request_is_mocked_and_provider_encoding_is_preserved(monkeypatch):
    requests = []

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"access_token": "new-access", "expires_in": 3600}

    class Session:
        @staticmethod
        def post(url, **kwargs):
            requests.append((url, kwargs))
            return Response()

    monkeypatch.setattr(account_oauth, "_session", lambda: nullcontext(Session()))
    codex = account_oauth.refresh_tokens("codex", "codex-refresh")
    claude = account_oauth.refresh_tokens("claude", "claude-refresh")

    assert codex["access_token"] == claude["access_token"] == "new-access"
    assert requests[0][0] == account_oauth.PROVIDERS["codex"]["token_url"]
    assert requests[0][1]["data"]["refresh_token"] == "codex-refresh"
    assert "json" not in requests[0][1]
    assert requests[1][0] == account_oauth.PROVIDERS["claude"]["token_url"]
    assert requests[1][1]["json"]["refresh_token"] == "claude-refresh"
    assert "data" not in requests[1][1]
    assert all(call[1]["allow_redirects"] is False for call in requests)
    assert codex["refresh_token"] == "codex-refresh"
    assert claude["refresh_token"] == "claude-refresh"


def test_loopback_callback_claim_requires_matching_pending_state_and_is_single_use():
    state = "state-sentinel"
    result = {"state": state, "status": "pending", "created_at": account_oauth._now_iso()}
    with account_oauth._sessions_lock:
        account_oauth._sessions.clear()
        account_oauth._sessions[state] = result
    handler = object.__new__(account_oauth._CallbackHandler)

    assert handler._claim_callback(result, "wrong-state") is False
    assert result["status"] == "pending"
    assert handler._claim_callback(result, state) is True
    assert handler._claim_callback(result, state) is False

    replacement = {"state": state, "status": "pending", "created_at": account_oauth._now_iso()}
    with account_oauth._sessions_lock:
        account_oauth._sessions[state] = replacement
    assert handler._claim_callback(result, state) is False


def callback_handler(monkeypatch, result, path):
    responses = []
    handler = object.__new__(account_oauth._CallbackHandler)
    handler.path = path
    handler.server = SimpleNamespace(oauth_provider=result["provider"])
    monkeypatch.setattr(
        account_oauth._CallbackHandler,
        "_respond",
        lambda self, status, body, html=False: responses.append((status, body, html)),
    )
    with account_oauth._sessions_lock:
        account_oauth._sessions[result["state"]] = result
    return handler, responses


def test_valid_callback_saves_account_once_and_replay_is_rejected(monkeypatch):
    state = "callback-state"
    result = {
        "state": state, "provider": "codex", "status": "pending",
        "redirect_uri": "http://127.0.0.1/auth/callback", "code_verifier": "verifier",
        "created_at": account_oauth._now_iso(),
    }
    handler, responses = callback_handler(
        monkeypatch, result, f"/auth/callback?code=authorization-code&state={state}",
    )
    calls = []

    def exchange(provider, code, verifier, redirect_uri, returned_state):
        calls.append((provider, code, verifier, redirect_uri, returned_state))
        return {"provider": "codex", "access_token": "callback-access", "refresh_token": "callback-refresh"}

    monkeypatch.setattr(account_oauth, "exchange_code", exchange)
    handler.do_GET()
    handler.do_GET()

    assert calls == [("codex", "authorization-code", "verifier", result["redirect_uri"], state)]
    assert result["status"] == "success"
    assert result["account_id"]
    assert len([row for row in accounts.list_accounts() if row.get("access_token") == "callback-access"]) == 1
    assert responses[0][0] == 200
    assert responses[1][0] == 400


def test_callback_rejects_expired_or_wrong_path_without_exchange(monkeypatch):
    expired_state = "expired-callback-state"
    expired = {
        "state": expired_state, "provider": "codex", "status": "pending",
        "redirect_uri": "http://127.0.0.1/auth/callback", "created_at": "2000-01-01T00:00:00+00:00",
    }
    handler, responses = callback_handler(
        monkeypatch, expired, f"/auth/callback?code=code&state={expired_state}",
    )
    monkeypatch.setattr(account_oauth, "exchange_code", lambda *args: pytest.fail("expired state exchanged"))
    handler.do_GET()
    assert responses[-1][0] == 400
    assert expired_state not in account_oauth._sessions

    state = "wrong-path-state"
    result = {
        "state": state, "provider": "codex", "status": "pending",
        "redirect_uri": "http://127.0.0.1/auth/callback", "created_at": account_oauth._now_iso(),
    }
    wrong_path, wrong_path_responses = callback_handler(
        monkeypatch, result, f"/wrong?code=code&state={state}",
    )
    wrong_path.do_GET()
    assert wrong_path_responses[-1][0] == 404
    assert result["status"] == "pending"


def test_callback_rejects_wrong_state_before_exchange_or_storage(monkeypatch):
    state = "expected-state"
    result = {
        "state": state, "provider": "codex", "status": "pending",
        "redirect_uri": "http://127.0.0.1/auth/callback", "created_at": account_oauth._now_iso(),
    }
    handler, responses = callback_handler(
        monkeypatch, result,
        "/auth/callback?code=authorization-code&state=other-state",
    )
    monkeypatch.setattr(account_oauth, "exchange_code", lambda *args: pytest.fail("wrong state exchanged"))
    before = accounts.list_accounts()
    handler.do_GET()
    assert responses[-1][0] == 400
    assert result["status"] == "pending"
    assert accounts.list_accounts() == before


def test_callback_rejects_duplicate_parameters_and_untrusted_oauth_error(monkeypatch):
    state = "malformed-state"
    result = {
        "state": state, "provider": "codex", "status": "pending",
        "redirect_uri": "http://127.0.0.1/auth/callback", "created_at": account_oauth._now_iso(),
    }
    handler, responses = callback_handler(
        monkeypatch, result,
        f"/auth/callback?code=one&code=two&state={state}",
    )
    handler.do_GET()
    assert responses[-1][0] == 400
    assert result["status"] == "pending"

    result["status"] = "pending"
    handler.path = f"/auth/callback?error=%3Cscript%3E&state={state}"
    handler.do_GET()
    assert result["status"] == "error"
    assert result["error"] == "授权被拒绝: authorization_failed"
    assert "<script>" not in responses[-1][1]


def test_callback_bounds_query_values_before_session_processing(monkeypatch):
    state = "bounded-state"
    result = {
        "state": state, "provider": "codex", "status": "pending",
        "redirect_uri": "http://127.0.0.1/auth/callback", "created_at": account_oauth._now_iso(),
    }
    handler, responses = callback_handler(
        monkeypatch, result,
        f"/auth/callback?code={'x' * 8193}&state={state}",
    )
    handler.do_GET()
    assert responses[-1][0] == 400
    assert result["status"] == "pending"


def test_refresh_does_not_overwrite_credentials_changed_during_request(monkeypatch):
    account = add_expired_account()

    def replace_credentials_then_return(provider, token):
        accounts.update_account(account["id"], access_token="newly-imported-access", refresh_token="newly-imported-refresh")
        return refreshed_payload()

    monkeypatch.setattr(account_oauth, "refresh_tokens", replace_credentials_then_return)
    with pytest.raises(RuntimeError, match="刷新租约已失效|账号凭证在刷新期间已变更或删除"):
        account_oauth.ensure_fresh_token(account)
    stored = accounts.get_account(account["id"])
    assert stored["access_token"] == "newly-imported-access"
    assert stored["refresh_token"] == "newly-imported-refresh"
    assert stored["last_error"] == ""


def test_refresh_owner_displaced_in_flight_cannot_commit_result(monkeypatch):
    from core import data as storage

    account = add_expired_account()

    def displace_owner_then_return(provider, token):
        lease_key = account_oauth._refresh_lease_key(provider, account["id"])
        conn = storage._sqlite_connection()
        try:
            owner = conn.execute(
                "SELECT owner FROM account_refresh_leases WHERE lease_key=?", (lease_key,),
            ).fetchone()[0]
        finally:
            conn.close()
        assert storage.release_account_refresh_lease(lease_key, owner)
        assert storage.acquire_account_refresh_lease(lease_key, "replacement-owner", 30)
        return refreshed_payload()

    monkeypatch.setattr(account_oauth, "refresh_tokens", displace_owner_then_return)
    with pytest.raises(RuntimeError, match="刷新租约已失效"):
        account_oauth.ensure_fresh_token(account)
    stored = accounts.get_account(account["id"])
    assert stored["access_token"] == "OLD-ACCESS-SENTINEL"
    assert stored["refresh_token"] == "OLD-REFRESH-SENTINEL"
    assert stored["last_error"] == ""


def test_refresh_lease_unavailable_and_wait_timeout_fail_closed(monkeypatch):
    from core import data as storage

    account = add_expired_account()
    monkeypatch.setattr(
        storage, "acquire_account_refresh_lease",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("local database unavailable")),
    )
    with pytest.raises(RuntimeError, match="刷新租约不可用"):
        account_oauth.ensure_fresh_token(account)

    monkeypatch.setattr(storage, "acquire_account_refresh_lease", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(account_oauth, "_REFRESH_LEASE_WAIT", 0.01)
    monkeypatch.setattr(account_oauth, "_REFRESH_LEASE_POLL", 0.001)
    with pytest.raises(RuntimeError, match="账号刷新等待其他进程超时"):
        account_oauth.ensure_fresh_token(account)
    stored = accounts.get_account(account["id"])
    assert stored["access_token"] == "OLD-ACCESS-SENTINEL"


def test_oauth_result_page_escapes_untrusted_message():
    page = account_oauth._result_page(False, "<img src=x onerror=alert(1)>")
    assert "&lt;img src=x onerror=alert(1)&gt;" in page
    assert "<img src=x" not in page

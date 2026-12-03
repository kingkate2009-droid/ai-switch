import concurrent.futures
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from core import data


def _isolate_store(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "DATA_DIR", tmp_path)
    monkeypatch.setattr(data, "DATA_PATH", tmp_path / "data.json")
    monkeypatch.setattr(data, "SQLITE_PATH", tmp_path / "ai-switch.db")
    monkeypatch.setattr(data, "USAGE_PATH", tmp_path / "usage.json")
    monkeypatch.setattr(data, "_OLD_DATA_DIR", tmp_path / "old")
    monkeypatch.setattr(data, "_OLD_DATA_PATH", tmp_path / "old" / "data.json")
    monkeypatch.setattr(data, "_SQLITE_READY", False)
    data._invalidate_doc_cache()


def test_storage_probe_reports_uninitialized_store_without_creating_it(monkeypatch, tmp_path):
    _isolate_store(monkeypatch, tmp_path)
    started = time.monotonic()
    status = data.get_storage_status(timeout_ms=100)
    elapsed = time.monotonic() - started
    assert status["responsive"] is False
    assert status["error"] == "database_not_initialized"
    assert elapsed < 0.2
    assert not data.SQLITE_PATH.exists()


def test_concurrent_document_and_kv_writes_are_consistent(monkeypatch, tmp_path):
    _isolate_store(monkeypatch, tmp_path)
    data._save_data({"vendors": [], "settings": {}, "backends": {}})

    def write(index):
        data.save_kv_payload(f"probe-{index}", {"index": index})
        with data._DATA_LOCK:
            current = data._load_data()
            current["settings"][f"probe_{index}"] = True
            data._save_data_core(current)
        return data.load_kv_payload(f"probe-{index}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(write, range(24)))

    assert rows == [{"index": index} for index in range(24)]
    status = data.get_storage_status()
    assert status["responsive"] is True
    assert status["readable"] is True
    loaded = data._load_data()
    assert all(loaded["settings"].get(f"probe_{index}") is True for index in range(24))


def test_account_refresh_leases_are_atomic_owned_and_expire(monkeypatch, tmp_path):
    _isolate_store(monkeypatch, tmp_path)
    data._save_data({"vendors": [], "settings": {}, "backends": {}})

    assert data.acquire_account_refresh_lease("lease:opaque", "owner-a", 10, now=100)
    assert not data.acquire_account_refresh_lease("lease:opaque", "owner-b", 10, now=101)
    assert not data.release_account_refresh_lease("lease:opaque", "owner-b")
    assert not data.acquire_account_refresh_lease("lease:opaque", "owner-b", 10, now=109.9)
    assert data.acquire_account_refresh_lease("lease:opaque", "owner-b", 10, now=110)
    assert not data.release_account_refresh_lease("lease:opaque", "owner-a")
    assert data.release_account_refresh_lease("lease:opaque", "owner-b")
    assert not data.release_account_refresh_lease("lease:opaque", "owner-b")

    conn = data._sqlite_connection()
    try:
        row = conn.execute("SELECT lease_key, owner, expires_at FROM account_refresh_leases").fetchone()
    finally:
        conn.close()
    assert row is None


def test_account_refresh_lease_renewal_and_fenced_kv_write(monkeypatch, tmp_path):
    _isolate_store(monkeypatch, tmp_path)
    data._save_data({"vendors": [], "settings": {}, "backends": {}})
    data.save_kv_payload("cas", {"value": "old"})
    now = time.time()

    assert data.acquire_account_refresh_lease("lease:fence", "owner-a", 30)
    assert data.renew_account_refresh_lease("lease:fence", "owner-a", 30)
    assert not data.renew_account_refresh_lease("lease:fence", "owner-b", 30)
    assert data.compare_and_swap_kv_payload(
        "cas", {"value": "old"}, {"value": "committed"},
        refresh_lease=("lease:fence", "owner-a"),
    )
    assert data.load_kv_payload("cas") == {"value": "committed"}

    data.save_kv_payload("cas", {"value": "second"})
    assert data.acquire_account_refresh_lease("lease:expired", "owner-old", 1, now=now - 3)
    assert not data.renew_account_refresh_lease("lease:expired", "owner-old", 30)
    assert not data.compare_and_swap_kv_payload(
        "cas", {"value": "second"}, {"value": "stale-expired"},
        refresh_lease=("lease:expired", "owner-old"),
    )
    assert data.acquire_account_refresh_lease("lease:expired", "owner-new", 30)
    assert not data.compare_and_swap_kv_payload(
        "cas", {"value": "second"}, {"value": "stale"},
        refresh_lease=("lease:expired", "owner-old"),
    )
    assert data.load_kv_payload("cas") == {"value": "second"}


def test_compare_and_swap_kv_payload_is_atomic(monkeypatch, tmp_path):
    _isolate_store(monkeypatch, tmp_path)
    data._save_data({"vendors": [], "settings": {}, "backends": {}})
    data.save_kv_payload("cas", {"value": "old"})
    assert not data.compare_and_swap_kv_payload("cas", {"value": "stale"}, {"value": "lost"})
    assert data.compare_and_swap_kv_payload("cas", {"value": "old"}, {"value": "new"})
    assert data.load_kv_payload("cas") == {"value": "new"}


def test_probe_is_bounded_when_an_external_writer_holds_lock(monkeypatch, tmp_path):
    _isolate_store(monkeypatch, tmp_path)
    data._save_data({"vendors": [], "settings": {}, "backends": {}})
    conn = data._sqlite_connection()
    conn.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        status = data.get_storage_status(timeout_ms=100)
        elapsed = time.monotonic() - started
    finally:
        conn.rollback()
        conn.close()
    assert status["responsive"] is True
    assert status["probe_ms"] < 250
    assert elapsed < 0.4


def test_storage_upgrade_adds_rotation_history_without_rewriting_app_state(monkeypatch, tmp_path):
    from core.account_rotation_history import read_rotation_history

    _isolate_store(monkeypatch, tmp_path)
    conn = data._sqlite_connection()
    original = [("document", '{ "vendors": [] }'), ("accounts", '{ "accounts": [] }')]
    try:
        conn.execute("CREATE TABLE app_state (key TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        conn.executemany("INSERT INTO app_state VALUES (?, ?)", original)
    finally:
        conn.close()

    data._ensure_sqlite()
    assert read_rotation_history("codex")[0] == []
    conn = data._sqlite_connection()
    try:
        assert conn.execute("SELECT key, payload FROM app_state ORDER BY key").fetchall() == sorted(original)
    finally:
        conn.close()


def test_concurrent_process_startup_initializes_one_consistent_store(tmp_path):
    script = """
from core.data import _load_data, get_storage_status
data = _load_data()
status = get_storage_status()
print(__import__('json').dumps({'vendors': len(data.get('vendors') or []), 'status': status}))
"""
    env = os.environ.copy()
    env.update({
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "AI_SWITCH_NO_SCHEDULER": "1",
        "AI_SWITCH_OPEN_BROWSER": "0",
        "AI_SWITCH_NO_BROWSER": "1",
    })
    repo_root = Path(__file__).resolve().parents[1]
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=str(repo_root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(6)
    ]
    results = [process.communicate(timeout=10) for process in processes]
    assert all(process.returncode == 0 for process in processes), results
    payloads = [json.loads(stdout.strip().splitlines()[-1]) for stdout, _ in results]
    assert all(item["vendors"] == 0 for item in payloads)
    assert all(item["status"]["responsive"] and item["status"]["readable"] for item in payloads)

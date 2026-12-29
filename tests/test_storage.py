import concurrent.futures
import json
import os
import sqlite3
import pytest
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


def test_document_cache_ignores_kv_but_tracks_external_writer(monkeypatch, tmp_path):
    _isolate_store(monkeypatch, tmp_path)
    data._ensure_sqlite()
    original = data._load_data()
    data.save_kv_payload('progress', {'line': 4})
    assert data._load_data() is original
    subprocess.run([sys.executable, '-c', '''
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute("UPDATE app_state SET payload=? WHERE key='document'", ('{"settings":{"external":true}}',))
''', str(data.SQLITE_PATH)], check=True, timeout=10)
    assert data.get_settings()['external'] is True


def test_wal_last_close_reopen_and_rollback(monkeypatch, tmp_path):
    _isolate_store(monkeypatch, tmp_path)
    data.save_kv_payload('probe', {'v': 1})
    if hasattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE'):
        assert (tmp_path / 'ai-switch.db-wal').stat().st_size > 32
    with pytest.raises(ValueError):
        with data.edit_kv_payload('probe', {}) as item:
            item['v'] = 2
            raise ValueError('abort')
    assert data.load_kv_payload('probe') == {'v': 1}
    db = data._sqlite_connection()
    try:
        assert db.execute('pragma synchronous').fetchone()[0] == 2
        assert db.execute('pragma wal_autocheckpoint').fetchone()[0] > 0
        assert db.execute('pragma quick_check').fetchone() == ('ok',)
    finally:
        db.close()
    monkeypatch.delattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE', raising=False)
    assert data.load_kv_payload('probe') == {'v': 1}


def test_wal_reclaims_peak_only_after_reader_releases_snapshot(monkeypatch, tmp_path):
    _isolate_store(monkeypatch, tmp_path)
    monkeypatch.setattr(data, '_WAL_RETAIN_BYTES', 128 * 1024)
    data.save_kv_payload('snapshot', 1)
    wal = tmp_path / 'ai-switch.db-wal'
    reader = data._sqlite_connection()
    try:
        reader.execute('BEGIN')
        query = "SELECT payload FROM app_state WHERE key='snapshot'"
        assert reader.execute(query).fetchone() == ('1',)
        data.save_kv_payload('snapshot', 'x' * 1024 * 1024)
        assert wal.stat().st_size > data._WAL_RETAIN_BYTES
        assert reader.execute(query).fetchone() == ('1',)
        reader.rollback()
        busy, frames, copied = reader.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
        assert not busy and copied == frames
        data.save_kv_payload('other', 2)
        assert wal.stat().st_size <= data._WAL_RETAIN_BYTES
        assert len(data.load_kv_payload('snapshot')) == 1024 * 1024
    finally:
        reader.close()


@pytest.mark.skipif(not hasattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE'), reason='last-close cleans WAL')
def test_short_lived_connections_reclaim_large_wal_without_losing_commits(monkeypatch, tmp_path):
    _isolate_store(monkeypatch, tmp_path)
    monkeypatch.setattr(data, '_WAL_RETAIN_BYTES', 128 * 1024)
    assert not data._trim_large_wal()
    assert not data.SQLITE_PATH.exists()
    for i in range(6):
        data.save_kv_payload('bulk', {'i': i, 'text': 'x' * 512 * 1024})
    wal = tmp_path / 'ai-switch.db-wal'
    assert wal.stat().st_size > data._WAL_RETAIN_BYTES
    assert data._trim_large_wal()
    assert wal.stat().st_size == 0
    assert data.load_kv_payload('bulk')['i'] == 5
    assert not data._trim_large_wal()
    db = data._sqlite_connection()
    try:
        db.execute('BEGIN')
        query = "SELECT payload FROM app_state WHERE key='bulk'"
        old = db.execute(query).fetchone()
        data.save_kv_payload('bulk', 6)
        start = time.monotonic()
        assert not data._trim_large_wal()
        assert time.monotonic() - start < 1
        assert db.execute(query).fetchone() == old
        db.rollback()
        db.execute('BEGIN IMMEDIATE')
        start = time.monotonic()
        assert not data._trim_large_wal()
        assert time.monotonic() - start < 1
        db.rollback()
        assert data._trim_large_wal()
        assert data.load_kv_payload('bulk') == 6
        assert db.execute('pragma quick_check').fetchone() == ('ok',)
    finally:
        db.close()


def test_concurrent_maintenance_start_only_one_worker(monkeypatch):
    import threading
    from types import SimpleNamespace
    threads = []
    class Worker:
        def __init__(self, **kwargs):
            self.alive = False
        def start(self):
            threads.append(self)
            self.alive = True
        def is_alive(self):
            return self.alive
    monkeypatch.setattr(data, '_wal_thread', None)
    monkeypatch.setattr(data, 'threading', SimpleNamespace(Thread=Worker, Event=threading.Event))
    barrier = threading.Barrier(8)
    def launch(_):
        barrier.wait(timeout=5)
        return data.start_wal_maintenance()
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(launch, range(8)))
    assert len(threads) == 1 and all(t is threads[0] for t in results)
    threads[0].alive = False
    assert data.start_wal_maintenance() is not threads[0]


def test_idle_keeper_reuses_wal_and_does_not_pin_a_snapshot(monkeypatch, tmp_path):
    import threading
    _isolate_store(monkeypatch, tmp_path)
    data._ensure_sqlite()
    started, stop = threading.Event(), threading.Event()
    original = data._trim_large_wal
    def tick():
        original()
        started.set()
    monkeypatch.setattr(data, '_trim_large_wal', tick)
    thread = threading.Thread(target=data._maintain_wal, args=(stop,))
    thread.start()
    try:
        assert started.wait(3)
        wal = tmp_path / 'ai-switch.db-wal'
        for i in range(5):
            with data._sqlite_connection() as db:
                db.execute('pragma wal_autocheckpoint=10')
                db.execute('INSERT OR REPLACE INTO app_state VALUES(?,zeroblob(262144))', ('keep',))
            db.close()
        assert wal.stat().st_size < 1024 * 1024
        monkeypatch.setattr(data, '_WAL_RETAIN_BYTES', 1024)
        assert original() and wal.stat().st_size == 0
    finally:
        stop.set()
        thread.join(3)
    assert not thread.is_alive()


def test_probe_returns_utf8_bytes_without_decoding_document(monkeypatch, tmp_path):
    _isolate_store(monkeypatch, tmp_path)
    data._ensure_sqlite()
    data.save_kv_payload('document', {'note': '库存测试'})
    size = len('{"note":"库存测试"}'.encode())
    assert data.get_storage_status()['document_bytes'] == size
    monkeypatch.setattr(sqlite3, 'sqlite_version_info', (3, 42, 0))
    assert data.get_storage_status()['document_bytes'] == size


def test_availability_sweep_writes_once_preserving_concurrent_edits(monkeypatch, tmp_path):
    _isolate_store(monkeypatch, tmp_path)
    probed = {str(i): {'id': str(i), 'api_url': 'old'} for i in range(305)}
    vendors = [dict(v, name='edited') for v in list(probed.values())[:-1]]
    vendors[0]['api_url'] = 'new'
    vendors[1]['availability_checked_at'] = 'newer'
    data._save_data({'vendors': vendors, 'settings': {}})
    results = {vid: {'checked_at': 't', 'reachable': False} for vid in probed}
    results['2'] = None
    del results['3']
    from unittest.mock import Mock
    save = Mock(wraps=data._save_sqlite_document)
    monkeypatch.setattr(data, '_save_sqlite_document', save)
    assert data.update_vendor_availability_bulk(probed, results) == 300
    save.assert_called_once()
    stored = data.get_vendors()
    assert len(stored) == 304 and all(v['name'] == 'edited' for v in stored)
    assert all('availability' not in v for v in stored[:4])
    assert all(v['availability'] == results[v['id']] for v in stored[4:])
    assert data.update_vendor_availability_bulk(probed, results) == 0
    save.assert_called_once()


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

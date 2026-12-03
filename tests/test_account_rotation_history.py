import os
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core import account_rotation_history as history, data


def record(**changes):
    fields = {
        "event_id": uuid4(), "provider": "codex", "completed_at": history.time.time() - 10,
        "from_account_id": "1", "to_account_id": "2",
    }
    fields.update(changes)
    return history.record_completed_rotation(**fields)


def test_history_scopes_deduplicates_and_prunes_on_write(monkeypatch):
    now = 1_700_000_000
    monkeypatch.setattr(history, "time", SimpleNamespace(time=lambda: now))
    expires = now - 604_799
    old_id = uuid4()
    event_id = uuid4()
    assert record(event_id=old_id, completed_at=expires)
    assert record(event_id=event_id, completed_at=now - 3)
    assert not record(event_id=event_id, provider="openai", completed_at=now - 3)
    with pytest.raises(ValueError, match="different change"):
        record(event_id=event_id, completed_at=now - 3, to_account_id="3")
    assert record(provider="gemini")
    now += 1

    rows, as_of = history.read_rotation_history("openai")
    assert as_of == now
    assert rows == [{"provider": "codex", "at": now - 4, "from_account_id": "1", "to_account_id": "2"}]
    with pytest.raises(ValueError, match="retained window"):
        record(event_id=old_id, completed_at=expires)
    assert record()
    conn = data._sqlite_connection()
    try:
        assert not conn.execute("SELECT 1 FROM account_rotation_history WHERE event_id=?", (old_id.hex,)).fetchone()
    finally:
        conn.close()


@pytest.mark.parametrize("fields", [
    {"provider": "not-an-adapter"}, {"event_id": "not-an-id"},
    {"to_account_id": "1"}, {"from_account_id": "synthetic-bearer-secret"},
    {"completed_at": float("nan")}, {"completed_at": 9_999_999_999},
])
def test_invalid_completed_record_is_not_written(fields):
    with pytest.raises(ValueError):
        record(**fields)
    assert history.read_rotation_history("codex")[0] == []


def test_reader_does_not_initialize_missing_database(tmp_path, monkeypatch):
    path = tmp_path / "missing.db"
    monkeypatch.setattr(data, "SQLITE_PATH", path)
    monkeypatch.setattr(data, "_ensure_sqlite", lambda: pytest.fail("read must not initialize the database"))
    with pytest.raises(history.RotationHistoryUnavailable):
        history.read_rotation_history("codex")
    assert not path.exists()


def test_reader_rejects_overflow_and_future_history(monkeypatch):
    assert record()
    monkeypatch.setattr(history, "MAX_HISTORY_ITEMS", 1)
    assert record()
    with pytest.raises(history.RotationHistoryUnavailable):
        history.read_rotation_history("codex")
    assert history.read_rotation_history("gemini")[0] == []

    conn = data._sqlite_connection()
    try:
        conn.execute(
            "INSERT INTO account_rotation_history VALUES (?, 'gemini', ?, '1', '2')",
            (uuid4().hex, time.time() + 60),
        )
    finally:
        conn.close()
    with pytest.raises(history.RotationHistoryUnavailable):
        history.read_rotation_history("gemini")


def test_concurrent_processes_deduplicate_and_publish_one_record():
    event_id = uuid4()
    script = """
import os
from uuid import UUID
from core.account_rotation_history import record_completed_rotation
print(record_completed_rotation(
    event_id=UUID(os.environ['EVENT_ID']), completed_at=float(os.environ['COMPLETED_AT']),
    provider='openai', from_account_id='1', to_account_id='2',
))
"""
    env = {**os.environ, "EVENT_ID": event_id.hex, "COMPLETED_AT": str(time.time())}
    with subprocess.Popen([sys.executable, "-c", script], env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as first, subprocess.Popen(
        [sys.executable, "-c", script], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as second:
        try:
            results = [proc.communicate(timeout=10) for proc in (first, second)]
        finally:
            for proc in (first, second):
                if proc.poll() is None:
                    proc.kill()
        assert first.returncode == second.returncode == 0, results
    assert sorted(stdout.strip() for stdout, _ in results) == ["False", "True"]
    assert len(history.read_rotation_history("codex")[0]) == 1


@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
def test_retry_after_writer_exits_without_acknowledgement(phase):
    event_id, at = uuid4(), time.time() - 1
    script = """
import os, sys
from uuid import UUID
from core import data
from core.account_rotation_history import record_completed_rotation
phase, uid, at = sys.argv[1:]
data._ensure_sqlite()
if phase == 'before_commit':
    connect = data._sqlite_connection
    def interrupted_connection():
        conn = connect()
        conn.set_trace_callback(lambda sql: os._exit(73) if sql == 'COMMIT' else None)
        return conn
    data._sqlite_connection = interrupted_connection
assert record_completed_rotation(event_id=UUID(uid), provider='codex', completed_at=float(at),
                                 from_account_id='1', to_account_id='2')
os._exit(74)
"""
    child = subprocess.run([sys.executable, "-c", script, phase, event_id.hex, str(at)],
                           timeout=10, capture_output=True, text=True)
    committed = phase == "after_commit"
    assert child.returncode == (74 if committed else 73), child.stderr
    expected = [{"provider": "codex", "at": at, "from_account_id": "1", "to_account_id": "2"}]
    assert history.read_rotation_history("codex")[0] == (expected if committed else [])
    assert record(event_id=event_id, completed_at=at) is (not committed)
    assert history.read_rotation_history("codex")[0] == expected

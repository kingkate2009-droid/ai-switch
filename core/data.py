import json
import logging
import math
import os
import re
import shutil
import sqlite3
import threading
import time
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from core.providers import normalize_api_url

DATA_DIR = Path.home() / ".ai-switch"

log = logging.getLogger(__name__)
DATA_PATH = DATA_DIR / "data.json"
SQLITE_PATH = DATA_DIR / "ai-switch.db"
USAGE_PATH = DATA_DIR / "usage.json"
_OLD_DATA_DIR = Path.home() / ".openclaw-auto-manager"
_OLD_DATA_PATH = _OLD_DATA_DIR / "data.json"
_DATA_LOCK = threading.RLock()


def _serialized_edit(fn):
    """Serialize the entire read/modify/write cycle, not just individual I/O calls."""
    from functools import wraps
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _DATA_LOCK:
            return fn(*args, **kwargs)
    return wrapped


_SQLITE_INIT_LOCK = threading.Lock()
_WAL_START_LOCK = threading.Lock()
_wal_thread = None
_SQLITE_WRITE_LOCK = threading.RLock()
_USAGE_LOCK = threading.RLock()
_SQLITE_READY = False


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)) or default)
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, maximum))


_SQLITE_BUSY_TIMEOUT_MS = _env_int("AI_SWITCH_SQLITE_BUSY_TIMEOUT_MS", 5000, 250, 30000)
_SQLITE_INIT_TIMEOUT_MS = _env_int("AI_SWITCH_SQLITE_INIT_TIMEOUT_MS", 1500, 250, 10000)
_WAL_RETAIN_BYTES = 64 * 1024 * 1024
# Parsed document memo. The main document is multi-MB (endpoint_capabilities
# dominate), and hot paths such as backend reconcile call _load_data() hundreds
# of times per push. Without this every call reopens SQLite and json.loads the
# whole payload (~90 ms), which turned a single push into minutes of pure
# parsing. Invalidated on every write; a cheap store-stamp check also drops the
# memo when another process rewrote the store, so readers never see stale state.
_DOC_CACHE: Optional[dict] = None
_DOC_CACHE_STAMP: Optional[tuple] = None
_DEFAULT_DATA = {
    "vendors": [],
    "settings": {
        "check_interval_seconds": 300,
        "health_check_enabled": False,
        "health_auto_disable": False,
        "access_token": "",
        "onboarding_done": False,
    },
    "backends": {},
}


def _migrate_old_data() -> None:
    if not DATA_PATH.exists() and _OLD_DATA_PATH.exists():
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_OLD_DATA_PATH, DATA_PATH)
        # Also migrate health cache
        old_cache = _OLD_DATA_DIR / "health_cache.json"
        if old_cache.exists():
            shutil.copy2(old_cache, DATA_DIR / "health_cache.json")
        print(f" Migrated data from {_OLD_DATA_PATH} to {DATA_PATH}")


def _ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def _configure_wal_close(conn):
    # Short-lived workers should not attempt an exclusive WAL checkpoint at
    # every last close. Keep SQLite's commit-time autocheckpoint and FULL sync.
    option = getattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE', None)
    if option is not None and hasattr(conn, 'setconfig'):
        conn.setconfig(option, True)


def _trim_large_wal() -> bool:
    """Best effort on the maintenance thread, never in a request or commit.

    When every connection closes between writes SQLite can rebuild the WAL
    index instead of reusing a fully checkpointed log. journal_size_limit
    alone then does not reclaim the old high-water mark. Let SQLite decide
    if the log can be reset; a busy reader or writer defers to the next pass.
    """
    wal = SQLITE_PATH.with_name(SQLITE_PATH.name + '-wal')
    try:
        if not _SQLITE_READY or not SQLITE_PATH.exists() or wal.stat().st_size <= _WAL_RETAIN_BYTES:
            return False
    except FileNotFoundError:
        return False
    conn = _sqlite_connection(timeout_ms=1)
    try:
        conn.execute('PRAGMA busy_timeout=0')
        return conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone() == (0, 0, 0)
    finally:
        conn.close()


def _maintain_wal(stop):
    # Keep one idle handle on the service thread. With NO_CKPT_ON_CLOSE,
    # otherwise every last close can force the next opener to rebuild the
    # WAL index. Never keep a cursor, transaction or read snapshot open.
    keeper = None
    identity = None
    try:
        while not stop.is_set():
            try:
                if _SQLITE_READY and SQLITE_PATH.exists():
                    st = SQLITE_PATH.stat()
                    current = (st.st_dev, st.st_ino)
                    if keeper is None or identity != current:
                        if keeper is not None:
                            keeper.close()
                        keeper = _sqlite_connection(timeout_ms=1)
                        keeper.execute('SELECT 1 FROM app_state LIMIT 1').fetchall()
                        identity = current
                    _trim_large_wal()
            except (OSError, sqlite3.Error) as exc:
                if keeper is not None:
                    keeper.close()
                    keeper = None
                log.warning('SQLite WAL maintenance deferred: %s', type(exc).__name__)
            stop.wait(60 if keeper is not None else 1)
    finally:
        if keeper is not None:
            keeper.close()


def start_wal_maintenance():
    """Start only from the service entry point, not on import or in CLI tools."""
    global _wal_thread
    with _WAL_START_LOCK:
        if _wal_thread is None or not _wal_thread.is_alive():
            _wal_thread = threading.Thread(target=_maintain_wal, args=(threading.Event(),),
                                           name='sqlite-wal-maintenance', daemon=True)
            _wal_thread.start()
        return _wal_thread


def _sqlite_connection(*, configure: bool = False, timeout_ms: Optional[int] = None) -> sqlite3.Connection:
    _ensure_dirs()
    busy_ms = max(1, int(timeout_ms if timeout_ms is not None else _SQLITE_BUSY_TIMEOUT_MS))
    conn = sqlite3.connect(str(SQLITE_PATH), timeout=busy_ms / 1000, isolation_level=None)
    try:
        _configure_wal_close(conn)
        _configure_connection(conn, busy_ms, configure)
    except BaseException:
        conn.close()
        raise
    return conn


def _configure_connection(conn, busy_ms, configure):
    conn.execute(f"PRAGMA busy_timeout={busy_ms}")
    # synchronous is connection-local and does not require a schema lock.
    conn.execute("PRAGMA synchronous=FULL")
    # Reclaim a large high-water mark on SQLite's next safe WAL reset. This
    # is connection-local; active readers/transactions can still grow the log.
    conn.execute(f"PRAGMA journal_size_limit={_WAL_RETAIN_BYTES}").fetchone()
    # Changing journal_mode is itself a locking operation. Do it once while
    # initializing the store instead of on every short-lived connection. A
    # process can still arrive during another process's first-time WAL switch,
    # so retry the bounded operation rather than failing startup immediately.
    if configure:
        deadline = time.monotonic() + busy_ms / 1000
        while True:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)


def load_kv_payload(key: str, default=None):
    """Read a JSON payload row from the SQLite app_state table (``default`` if absent)."""
    _ensure_sqlite()
    conn = _sqlite_connection()
    try:
        row = conn.execute("SELECT payload FROM app_state WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        return json.loads(row[0])
    finally:
        conn.close()


def save_kv_payload(key: str, payload) -> None:
    """Write/overwrite a JSON payload row in the SQLite app_state table."""
    _ensure_sqlite()
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with _SQLITE_WRITE_LOCK:
        conn = _sqlite_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR REPLACE INTO app_state(key, payload) VALUES(?, ?)",
                (key, encoded),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


@contextmanager
def edit_kv_payload(key, default):
    """Edit one JSON container in place, atomically across workers. No nested writes."""
    _ensure_sqlite()
    conn = _sqlite_connection()
    try:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT payload FROM app_state WHERE key=?', (key,)).fetchone()
        value = json.loads(row[0]) if row else default
        yield value
        conn.execute('INSERT OR REPLACE INTO app_state(key,payload) VALUES(?,?)',
                     (key, json.dumps(value, ensure_ascii=False, separators=(',', ':'))))
        conn.commit()
    finally:
        conn.close()  # rolls back on exception


def compare_and_swap_kv_payload(key: str, expected, replacement, *, refresh_lease: Optional[tuple[str, str]] = None) -> bool:
    """Atomically replace a JSON KV row only if it still matches ``expected``.

    The comparison and write share one ``BEGIN IMMEDIATE`` transaction, which
    lets credential refresh paths reject a stale read even when another process
    imports or edits the same account concurrently. A fenced refresh must
    still own an unexpired lease in the same transaction as the write.
    """
    if not isinstance(key, str) or not key:
        raise ValueError("key must be a nonempty string")
    expected_json = json.dumps(expected, ensure_ascii=False, separators=(",", ":"))
    replacement_json = json.dumps(replacement, ensure_ascii=False, separators=(",", ":"))
    _ensure_sqlite()
    with _SQLITE_WRITE_LOCK:
        conn = _sqlite_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT payload FROM app_state WHERE key=?", (key,)).fetchone()
            if row is None or row[0] != expected_json:
                conn.rollback()
                return False
            if refresh_lease is not None and not conn.execute(
                "SELECT 1 FROM account_refresh_leases WHERE lease_key=? AND owner=? AND expires_at>?",
                (*refresh_lease, time.time()),
            ).fetchone():
                conn.rollback()
                return False
            conn.execute("UPDATE app_state SET payload=? WHERE key=?", (replacement_json, key))
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _valid_json_source() -> tuple[dict, str]:
    """Find the newest valid legacy JSON snapshot for the SQLite migration."""
    candidates = [DATA_PATH, *_backup_candidates()]
    for path in candidates:
        if not path.exists():
            continue
        try:
            data = _read_json_file(path)
            if isinstance(data.get("vendors"), list):
                return data, path.name
        except Exception:
            continue
    return dict(_DEFAULT_DATA), "empty"


def _harden_db_perms() -> None:
    """Lock the SQLite store (and its WAL/SHM sidecars) to owner-only.

    The store now also holds OAuth login tokens that used to live in a 0600
    accounts.json; the document already carried API keys, so this closes the
    gap for the whole store.
    """
    for p in (SQLITE_PATH, SQLITE_PATH.with_name(SQLITE_PATH.name + "-wal"),
              SQLITE_PATH.with_name(SQLITE_PATH.name + "-shm")):
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass


def _ensure_sqlite() -> None:
    """Create the SQL store and migrate legacy JSON exactly once."""
    global _SQLITE_READY
    if _SQLITE_READY and SQLITE_PATH.exists():
        _harden_db_perms()
        return
    with _SQLITE_INIT_LOCK:
        if _SQLITE_READY and SQLITE_PATH.exists():
            return
        conn = _sqlite_connection(configure=True, timeout_ms=_SQLITE_INIT_TIMEOUT_MS)
        try:
            # Keep schema creation and the first document visible as one
            # transaction. A second process must see either a ready store or
            # a bounded lock error, never a half-initialized document.
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            # Track document changes even from older writers and direct SQL.
            conn.execute('CREATE TABLE IF NOT EXISTS document_revision (id INTEGER PRIMARY KEY, token BLOB NOT NULL)')
            conn.execute('INSERT OR IGNORE INTO document_revision VALUES(1, randomblob(16))')
            for event, condition in [('INSERT', "NEW.key='document'"), ('DELETE', "OLD.key='document'"),
                                     ('UPDATE', "OLD.key='document' OR NEW.key='document'")]:
                conn.execute(f'''CREATE TRIGGER IF NOT EXISTS document_revision_{event}
                    AFTER {event} ON app_state WHEN {condition} BEGIN
                    UPDATE document_revision SET token=randomblob(16) WHERE id=1;
                    END''')
            conn.execute(
                """CREATE TABLE IF NOT EXISTS account_refresh_leases (
                    lease_key TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )"""
            )
            conn.execute('''CREATE TABLE IF NOT EXISTS media_jobs (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, claim TEXT UNIQUE NOT NULL, fingerprint TEXT NOT NULL,
                expires INTEGER NOT NULL, state TEXT NOT NULL, binding TEXT, status INTEGER, mime TEXT, result BLOB)''')
            conn.execute('CREATE INDEX IF NOT EXISTS media_jobs_expiry ON media_jobs(expires)')
            conn.execute(
                """CREATE TABLE IF NOT EXISTS account_rotation_history (
                    event_id TEXT PRIMARY KEY NOT NULL,
                    provider TEXT NOT NULL,
                    completed_at REAL NOT NULL CHECK(completed_at >= 0),
                    from_account_id TEXT NOT NULL,
                    to_account_id TEXT NOT NULL CHECK(from_account_id <> to_account_id)
                )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS account_rotation_provider_time "
                "ON account_rotation_history(provider, completed_at)"
            )
            row = conn.execute("SELECT payload FROM app_state WHERE key='document'").fetchone()
            source = ""
            data = None
            if row is None:
                data, source = _valid_json_source()
                conn.execute(
                    "INSERT OR REPLACE INTO app_state(key, payload) VALUES('document', ?)",
                    (json.dumps(data, ensure_ascii=False, separators=(",", ":")),),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO app_state(key, payload) VALUES('migration', ?)",
                    (json.dumps({"source": source, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, ensure_ascii=False),),
                )
            conn.commit()
            if row is None:
                log.info("SQLite data store initialized from %s (%d vendors)", source, len(data.get("vendors") or []))
                # Keep legacy snapshots for manual rollback, but never use them at runtime.
                for path in [DATA_PATH, *_backup_candidates()]:
                    if path.exists():
                        archived = path.with_name(path.name + ".legacy")
                        try:
                            if not archived.exists():
                                path.replace(archived)
                        except OSError:
                            pass
        except Exception:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
        _SQLITE_READY = True
        _harden_db_perms()


def _validate_refresh_lease_identity(lease_key: str, owner: str) -> None:
    if not isinstance(lease_key, str) or not lease_key or len(lease_key) > 256:
        raise ValueError("lease_key must be a nonempty bounded string")
    if not isinstance(owner, str) or not owner or len(owner) > 256:
        raise ValueError("owner must be a nonempty bounded string")


def _write_account_refresh_lease(lease_key: str, owner: str, ttl_seconds: float, *,
                                 now: Optional[float], renew: bool) -> bool:
    _validate_refresh_lease_identity(lease_key, owner)
    if isinstance(ttl_seconds, bool) or isinstance(now, bool):
        raise ValueError("lease time must be numeric")
    try:
        ttl = float(ttl_seconds)
        fixed_time = None if now is None else float(now)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("lease time must be numeric") from None
    if not (0 < ttl <= 3600) or (fixed_time is not None and not math.isfinite(fixed_time)):
        raise ValueError("lease time is outside the allowed range")
    _ensure_sqlite()
    with _SQLITE_WRITE_LOCK:
        conn = _sqlite_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # A contender may have waited for SQLite's writer lock. Sample the
            # clock after obtaining it so the claim doesn't start out expired.
            current = time.time() if fixed_time is None else fixed_time
            expires = current + ttl
            if not math.isfinite(expires) or expires <= current:
                raise ValueError("lease expiry is outside the allowed range")
            if renew:
                cursor = conn.execute(
                    "UPDATE account_refresh_leases SET expires_at=? WHERE lease_key=? AND owner=? AND expires_at>?",
                    (expires, lease_key, owner, current),
                )
            else:
                cursor = conn.execute(
                    """INSERT INTO account_refresh_leases(lease_key, owner, expires_at) VALUES(?, ?, ?)
                       ON CONFLICT(lease_key) DO UPDATE SET owner=excluded.owner, expires_at=excluded.expires_at
                       WHERE account_refresh_leases.expires_at<=?""",
                    (lease_key, owner, expires, current),
                )
                if cursor.rowcount:
                    conn.execute("DELETE FROM account_refresh_leases WHERE expires_at<=?", (current,))
            conn.commit()
            return cursor.rowcount == 1
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def acquire_account_refresh_lease(lease_key: str, owner: str, ttl_seconds: float, *, now: Optional[float] = None) -> bool:
    """Claim an absent or expired lease. Never replace an active owner."""
    return _write_account_refresh_lease(lease_key, owner, ttl_seconds, now=now, renew=False)


def renew_account_refresh_lease(lease_key: str, owner: str, ttl_seconds: float, *, now: Optional[float] = None) -> bool:
    """Extend a lease without taking over or reviving an expired lease."""
    return _write_account_refresh_lease(lease_key, owner, ttl_seconds, now=now, renew=True)


def account_refresh_lease_is_current(lease_key: str, owner: str) -> bool:
    """Check current ownership for safe diagnostics; writes must still be fenced."""
    _validate_refresh_lease_identity(lease_key, owner)
    _ensure_sqlite()
    conn = _sqlite_connection()
    try:
        return bool(conn.execute(
            "SELECT 1 FROM account_refresh_leases WHERE lease_key=? AND owner=? AND expires_at>?",
            (lease_key, owner, time.time()),
        ).fetchone())
    finally:
        conn.close()


def release_account_refresh_lease(lease_key: str, owner: str) -> bool:
    """Release only a lease still owned by this process/request."""
    _validate_refresh_lease_identity(lease_key, owner)
    _ensure_sqlite()
    with _SQLITE_WRITE_LOCK:
        conn = _sqlite_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "DELETE FROM account_refresh_leases WHERE lease_key=? AND owner=?",
                (lease_key, owner),
            )
            conn.commit()
            return cursor.rowcount > 0
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _invalidate_doc_cache() -> None:
    """Drop the parsed-document memo so the next read re-reads SQLite."""
    global _DOC_CACHE, _DOC_CACHE_STAMP
    _DOC_CACHE = None
    _DOC_CACHE_STAMP = None


def _doc_store_stamp() -> tuple:
    """Cheap fingerprint of the SQLite store (main + WAL) for external writes."""
    stamp = []
    for path in (SQLITE_PATH, SQLITE_PATH.with_name(SQLITE_PATH.name + "-wal")):
        try:
            st = path.stat()
            stamp.append((st.st_ino, st.st_mtime_ns, st.st_size))
        except OSError:
            stamp.append((0, 0))
    return tuple(stamp)


def _load_sqlite_document() -> dict:
    _ensure_sqlite()
    conn = _sqlite_connection()
    try:
        row = conn.execute("SELECT payload FROM app_state WHERE key='document'").fetchone()
        if not row:
            return dict(_DEFAULT_DATA)
        data = json.loads(row[0])
        return data if isinstance(data, dict) else dict(_DEFAULT_DATA)
    finally:
        conn.close()


def _save_sqlite_document(data: dict) -> None:
    _ensure_sqlite()
    if not isinstance(data, dict):
        raise TypeError("data must be a dict")
    # Drop the parsed-document memo first: any read after this write must see
    # the new payload (covers the failed-write case as well).
    _invalidate_doc_cache()
    with _SQLITE_WRITE_LOCK:
        conn = _sqlite_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR REPLACE INTO app_state(key, payload) VALUES('document', ?)",
                (json.dumps(data, ensure_ascii=False, separators=(",", ":")),),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def get_storage_status(*, timeout_ms: int = 750) -> dict:
    """Run a bounded read probe for the SQLite store.

    This deliberately avoids ``_ensure_sqlite`` so a health/status request can
    report an uninitialized or locked store without waiting on initialization.
    """
    started = time.monotonic()
    path = str(SQLITE_PATH)
    base = {
        "path": path,
        "exists": SQLITE_PATH.exists(),
        "busy_timeout_ms": max(1, int(timeout_ms)),
        "responsive": False,
        "readable": False,
        "probe_ms": None,
        "error": None,
    }
    if not base["exists"]:
        base["error"] = "database_not_initialized"
        return base
    conn = None
    try:
        conn = _sqlite_connection(timeout_ms=timeout_ms)
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_state'"
        ).fetchone()
        if not table:
            base["error"] = "app_state_table_missing"
            return base
        # octet_length uses the record header, avoiding a full scan of the
        # multi-MB UTF-8 inventory for every monitor refresh (SQLite 3.43+).
        size = 'octet_length(payload)' if sqlite3.sqlite_version_info >= (3, 43) else 'length(CAST(payload AS BLOB))'
        row = conn.execute(f"SELECT {size} FROM app_state WHERE key='document' LIMIT 1").fetchone()
        base["responsive"] = True
        base["readable"] = row is not None
        base["document_bytes"] = int(row[0] or 0) if row else 0
        return base
    except (sqlite3.Error, OSError, ValueError) as exc:
        base["error"] = str(exc)[:200]
        return base
    finally:
        base["probe_ms"] = round((time.monotonic() - started) * 1000, 1)
        if conn is not None:
            conn.close()


def _backup_candidates() -> list[Path]:
    return [
        DATA_PATH.with_suffix(DATA_PATH.suffix + ".bak"),
        DATA_PATH.with_suffix(DATA_PATH.suffix + ".bak.1"),
        DATA_PATH.with_suffix(DATA_PATH.suffix + ".bak.2"),
    ]


def _read_json_file(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"data root must be object, got {type(data).__name__}")
    return data


def _quarantine_corrupt(path: Path) -> Path:
    ts = time.strftime("%Y%m%d-%H%M%S")
    dest = path.with_name(f"{path.name}.corrupt-{ts}")
    try:
        shutil.copy2(path, dest)
    except OSError:
        dest = path
    return dest


def _mark_data_recovery(data: dict, *, source: str, vendors: int, empty: bool = False) -> dict:
    """Attach a one-shot UI notice that data was restored from backup."""
    if not isinstance(data, dict):
        data = dict(_DEFAULT_DATA)
    settings = data.setdefault("settings", {})
    settings["data_recovery"] = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": source or "",
        "vendors": int(vendors or 0),
        "empty": bool(empty),
        "acked": False,
    }
    return data


def _recover_data_from_backups(err: Exception) -> dict:
    """Quarantine corrupt data.json and restore the newest valid backup."""
    corrupt = _quarantine_corrupt(DATA_PATH) if DATA_PATH.exists() else None
    log.error("data.json is corrupt (%s); attempting backup restore (quarantine=%s)", err, corrupt)
    for bak in _backup_candidates():
        if not bak.exists():
            continue
        try:
            data = _read_json_file(bak)
            n = len(data.get("vendors") or [])
            data = _mark_data_recovery(data, source=bak.name, vendors=n, empty=False)
            # restore recovered file as active data.json (include recovery notice)
            tmp = DATA_PATH.with_suffix(DATA_PATH.suffix + ".recover-tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(DATA_PATH)
            log.warning("Restored data.json from %s (%s vendors)", bak.name, n)
            return data
        except Exception as e:
            log.warning("backup %s unusable: %s", bak.name, e)
    log.error("No valid backup found; starting with empty data")
    data = _mark_data_recovery(dict(_DEFAULT_DATA), source="", vendors=0, empty=True)
    try:
        tmp = DATA_PATH.with_suffix(DATA_PATH.suffix + ".recover-tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(DATA_PATH)
    except Exception:
        pass
    return data


def _atomic_write_json(path: Path, payload) -> None:
    """Atomic JSON write with fsync (no rotating backups)."""
    _ensure_dirs()
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def _load_usage_raw() -> list:
    """Load usage records from the SQLite store (empty list if missing/corrupt)."""
    with _USAGE_LOCK:
        try:
            recs = load_kv_payload("usage")
            if recs is None:
                # one-time migration from the legacy usage.json
                if USAGE_PATH.exists():
                    try:
                        raw = _read_json_file(USAGE_PATH)
                        raw_recs = raw.get("records") if isinstance(raw, dict) else raw
                        recs = raw_recs if isinstance(raw_recs, list) else []
                        save_kv_payload("usage", {"format": "ai-switch-usage", "version": 1, "records": recs})
                    except Exception:
                        recs = []
                else:
                    recs = []
            if isinstance(recs, dict):
                recs = recs.get("records")
            if not isinstance(recs, list):
                return []
            return recs
        except Exception as e:
            log.warning("usage store unreadable (%s); starting empty", e)
            return []


def _save_usage_raw(records: list) -> None:
    with _USAGE_LOCK:
        if not isinstance(records, list):
            raise TypeError("usage records must be a list")
        save_kv_payload("usage", {
            "format": "ai-switch-usage",
            "version": 1,
            "records": records,
        })


def _migrate_usage_out_of_data(data: dict) -> dict:
    """Move legacy data['usage'] into usage.json and strip from main config."""
    if not isinstance(data, dict) or "usage" not in data:
        return data
    legacy = data.get("usage")
    if not isinstance(legacy, list):
        data = dict(data)
        data.pop("usage", None)
        return data
    try:
        existing = _load_usage_raw()
        if legacy:
            # merge: prefer existing usage.json, append legacy not already present
            seen = set()
            for r in existing:
                if not isinstance(r, dict):
                    continue
                sid = str(r.get("source_id") or "")
                if sid:
                    seen.add("sid:" + sid)
                else:
                    seen.add("fp:%s|%s|%s|%s" % (
                        r.get("timestamp"), r.get("model"), r.get("total_tokens"), r.get("provider"),
                    ))
            merged = list(existing)
            for r in legacy:
                if not isinstance(r, dict):
                    continue
                sid = str(r.get("source_id") or "")
                key = ("sid:" + sid) if sid else ("fp:%s|%s|%s|%s" % (
                    r.get("timestamp"), r.get("model"), r.get("total_tokens"), r.get("provider"),
                ))
                if key in seen:
                    continue
                seen.add(key)
                merged.append(r)
            # re-id sequentially for stability
            for i, r in enumerate(merged, start=1):
                if isinstance(r, dict):
                    r["id"] = str(i)
            _save_usage_raw(merged)
            log.info(
                "Migrated usage out of data.json → usage store (%d legacy + %d existing → %d)",
                len(legacy), len(existing), len(merged),
            )
        elif not existing:
            _save_usage_raw([])
    except Exception as e:
        log.warning("usage migration failed: %s", e)
        return data
    data = dict(data)
    data.pop("usage", None)
    try:
        # persist stripped main config immediately so next load stays lean
        _save_data_core(data)
    except Exception as e:
        log.warning("failed to strip usage from data.json: %s", e)
    return data


def _load_data() -> dict:
    global _DOC_CACHE, _DOC_CACHE_STAMP
    with _DATA_LOCK:
        _ensure_sqlite()
        stamp = _doc_store_stamp()
        if _DOC_CACHE is not None and _DOC_CACHE_STAMP and _DOC_CACHE_STAMP[0] == stamp:
            return _DOC_CACHE
        # A task progress write changes the WAL but not the inventory. Sample
        # before reading the document so a racing commit forces a later miss.
        conn = _sqlite_connection()
        try:
            revision = conn.execute('SELECT token FROM document_revision WHERE id=1').fetchone()
        finally:
            conn.close()
        if revision and _DOC_CACHE is not None and _DOC_CACHE_STAMP and _DOC_CACHE_STAMP[1] == revision:
            _DOC_CACHE_STAMP = (stamp, revision)
            return _DOC_CACHE
        data = _load_sqlite_document()
        # one-time / residual: split usage out of main config
        if isinstance(data, dict) and "usage" in data:
            data = _migrate_usage_out_of_data(data)
        if isinstance(data, dict):
            data = _hydrate_secrets_in_memory(data)
        _DOC_CACHE = data
        _DOC_CACHE_STAMP = (stamp, revision)
        return data


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def _save_data_core(data: dict) -> None:
    """Persist the application document transactionally in SQLite."""
    # never persist clearly broken payload
    if not isinstance(data, dict):
        raise TypeError("data must be a dict")
    # never keep usage in main config (separate usage.json)
    if "usage" in data:
        data = dict(data)
        data.pop("usage", None)
    # Encrypt secrets before storing the document in SQLite.
    data = _prepare_data_for_disk(data)
    _save_sqlite_document(data)


def _save_data(data: dict) -> None:
    """Persist one document transactionally in SQLite."""
    with _DATA_LOCK:
        _save_data_core(data)


def _next_id(items: list) -> str:
    return str(max((int(i.get("id", 0)) for i in items), default=0) + 1)


def get_vendors(*, include_archived: bool = False) -> list[dict]:
    """All vendors. By default excludes archived vendors (and their keys).

    Pass ``include_archived=True`` for the archive list route.
    """
    vendors = _load_data().get("vendors", [])
    if include_archived:
        return vendors
    out = []
    for v in vendors:
        if v.get("archived"):
            continue
        keys = [k for k in v.get("keys", []) if not k.get("archived")]
        if keys != v.get("keys"):
            v = dict(v)
            v["keys"] = keys
        out.append(v)
    return out


def get_archived_vendors() -> list[dict]:
    """Vendors that are archived, or vendors with at least one archived key."""
    results = []
    for v in _load_data().get("vendors", []):
        archived_keys = [k for k in v.get("keys", []) if k.get("archived")]
        if v.get("archived") or archived_keys:
            item = dict(v)
            item["keys"] = archived_keys
            item["partially_archived"] = bool(archived_keys) and not v.get("archived")
            results.append(item)
    return results


def get_vendor(vendor_id: str) -> Optional[dict]:
    for v in _load_data().get("vendors", []):
        if v["id"] == vendor_id:
            return v
    return None


def vendor_headers(vendor: Optional[dict]) -> dict:
    """Public accessor for a vendor's custom request headers (always a dict)."""
    return _normalize_headers((vendor or {}).get("headers"))


@_serialized_edit
def archive_key(vendor_id: str, key_id: str, archived: bool = True) -> Optional[dict]:
    """Archive (or restore) one key. Returns updated key, or None if not found."""
    data = _load_data()
    for v in data["vendors"]:
        if v["id"] != vendor_id:
            continue
        for k in v.get("keys", []):
            if str(k["id"]) == str(key_id):
                k["archived"] = bool(archived)
                _save_data(data)
                return k
    return None


@_serialized_edit
def archive_vendor(vendor_id: str, archived: bool = True, *, archive_keys: bool = True) -> Optional[dict]:
    """Archive (or restore) a vendor.

    When archiving, marks the vendor and (by default) all its keys archived.
    When restoring, clears the vendor + key archive flags.
    """
    data = _load_data()
    for v in data["vendors"]:
        if v["id"] != vendor_id:
            continue
        v["archived"] = bool(archived)
        for k in v.get("keys", []):
            if archived:
                if archive_keys:
                    k["archived"] = True
            else:
                k["archived"] = False
        _save_data(data)
        return v
    return None


def _normalize_headers(raw) -> dict:
    """Normalize a vendor's custom request headers to {name: value}.

    Used when AI Switch calls the vendor (probes, balance) and when the proxy
    forwards traffic upstream. Names/values are trimmed, blanks dropped, and
    sizes capped so a paste can't bloat the data file.
    """
    if raw is None:
        return {}
    if isinstance(raw, str):
        import json as _json
        try:
            raw = _json.loads(raw)
        except Exception:
            return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, val in raw.items():
        name = str(k or "").strip()
        if not name:
            continue
        value = str(val if val is not None else "").strip()
        out[name[:80]] = value[:1000]
        if len(out) >= 40:
            break
    return out


def _normalize_tags(raw) -> list[str]:
    """Normalize tags list: strip, lower for dedupe key, preserve display casing of first seen."""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace(";", ",").split(",")]
        raw = parts
    if not isinstance(raw, (list, tuple)):
        return []
    out, seen = [], set()
    for t in raw:
        s = str(t or "").strip()
        if not s:
            continue
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(s[:48])
    return out[:20]


@_serialized_edit
def add_vendor(name: str, provider: str, api_url: str, endpoint_type: str = "openai",
               thinking_disabled: bool = False, proxy_target: str = "", tags=None,
               checkin_url: str = "", vtype: str = "", *, headers=None,
               browser_checkin_enabled: Optional[bool] = None,
               force_new: bool = False) -> dict:
    """Create vendor. Same normalized API URL auto-merges into existing (unless force_new)."""
    from core.quality_regression import rotate_route

    url = normalize_api_url(api_url)
    vtype = _normalize_vendor_type(vtype)
    if not force_new and url:
        existing = find_vendor_by_url(url, endpoint_type=endpoint_type)
        if existing:
            patch = {}
            if name and not (existing.get("name") or "").strip():
                patch["name"] = name
            if checkin_url and not (existing.get("checkin_url") or "").strip():
                patch["checkin_url"] = checkin_url
            if browser_checkin_enabled is not None and "browser_checkin_enabled" not in existing:
                patch["browser_checkin_enabled"] = browser_checkin_enabled
            if proxy_target and not (existing.get("proxy_target") or "").strip():
                patch["proxy_target"] = proxy_target
            if tags:
                merged_tags = _normalize_tags(list(existing.get("tags") or []) + list(tags or []))
                if merged_tags != (existing.get("tags") or []):
                    patch["tags"] = merged_tags
            if vtype and not (existing.get("vtype") or ""):
                patch["vtype"] = vtype
            norm_headers = _normalize_headers(headers)
            if norm_headers:
                merged_headers = dict(existing.get("headers") or {})
                merged_headers.update(norm_headers)
                if merged_headers != (existing.get("headers") or {}):
                    patch["headers"] = merged_headers
            # Prefer /v1 OpenAI URL when existing lacks version path
            cur = (existing.get("api_url") or "").rstrip("/")
            if url.lower().endswith("/v1") and not cur.lower().endswith("/v1"):
                if vendor_url_merge_key(url) == vendor_url_merge_key(cur):
                    patch["api_url"] = url
            if patch:
                updated = update_vendor(str(existing["id"]), **patch) or existing
            else:
                updated = existing
            out = dict(updated)
            out["_existing"] = True
            return out

    data = _load_data()
    vendor = {
        "id": _next_id(data.get("vendors", [])),
        "name": name,
        "provider": provider,
        "api_url": url,
        "endpoint_type": endpoint_type,
        "thinking_disabled": thinking_disabled,
        "proxy_target": proxy_target,
        "checkin_url": (checkin_url or "").strip(),
        "checkin_enabled": True,
        "browser_checkin_enabled": browser_checkin_enabled is not False,
        "tags": _normalize_tags(tags),
        "vtype": vtype,
        "headers": _normalize_headers(headers),
        "archived": False,
        "access_token_user_id": "",
        "status": "normal",
        "availability": None,
        "availability_checked_at": "",
        "keys": [],
    }
    rotate_route(vendor)
    data["vendors"].append(vendor)
    _save_data(data)
    return vendor


def _normalize_vendor_type(raw) -> str:
    """Normalize vendor type: public|relay|key (公益站/中转站/纯KEY)."""
    s = str(raw or "").strip().lower()
    if s in ("public", "公益站", "gongyi", "public-welfare"):
        return "public"
    if s in ("relay", "中转站", "transfer"):
        return "relay"
    if s in ("key", "纯key", "纯KEY", "raw", "official"):
        return "key"
    return ""


def _normalize_vendor_status(raw) -> str:
    """Vendor lifecycle status: unreachable|registrable|normal|banned."""
    s = str(raw or "").strip().lower()
    if s in ("unreachable", "无法访问", "down", "offline"):
        return "unreachable"
    if s in ("registrable", "可注册", "register", "signup"):
        return "registrable"
    if s in ("banned", "已封禁", "blocked", "disabled"):
        return "banned"
    if s in ("normal", "正常", "active", "ok"):
        return "normal"
    return "normal"


@_serialized_edit
def record_checkin(vendor_id: str, date: str, entry: dict, keep_days: int = 60) -> Optional[dict]:
    """Persist one day's check-in result on a vendor.

    ``checkin_log`` is a dict keyed by ``YYYY-MM-DD``, pruned to the newest
    ``keep_days`` entries. On success the date is mirrored into
    ``checkin_last`` so the daily "already signed in" badge survives refresh.
    """
    data = _load_data()
    for v in data["vendors"]:
        if v["id"] != vendor_id:
            continue
        log = v.get("checkin_log")
        if not isinstance(log, dict):
            log = {}
        log[str(date)] = {
            "status": str(entry.get("status") or ""),
            "reward": entry.get("reward"),
            "error": str(entry.get("error") or "")[:300],
            "ts": entry.get("ts") or "",
            "method": entry.get("method") if entry.get("method") in ('api', 'browser', 'browser_script') else 'unknown',
        }
        if len(log) > keep_days:
            for old in sorted(log.keys())[:-keep_days]:
                log.pop(old, None)
        v["checkin_log"] = log
        if entry.get("status") in ("success", "done"):
            v["checkin_last"] = str(date)
        _save_data(data)
        return v
    return None


@_serialized_edit
def record_key_checkin(vendor_id: str, key_id: str, date: str, entry: dict, keep_days: int = 60) -> Optional[dict]:
    """Persist check-in history for one account key without overwriting siblings."""
    data = _load_data()
    for vendor in data.get("vendors", []):
        if str(vendor.get("id")) != str(vendor_id):
            continue
        for key in vendor.get("keys", []):
            if str(key.get("id")) != str(key_id):
                continue
            log = key.get("checkin_log") if isinstance(key.get("checkin_log"), dict) else {}
            log[str(date)] = {
                "status": str(entry.get("status") or ""),
                "reward": entry.get("reward"),
                "error": str(entry.get("error") or "")[:300],
                "ts": entry.get("ts") or "",
                "method": entry.get("method") if entry.get("method") in ('api', 'browser', 'browser_script') else 'unknown',
            }
            if len(log) > keep_days:
                for old in sorted(log)[:-keep_days]:
                    log.pop(old, None)
            key["checkin_log"] = log
            if entry.get("status") in ("success", "done"):
                key["checkin_last"] = str(date)
            _save_data(data)
            return key
    return None


def update_vendor(vendor_id: str, **kwargs) -> Optional[dict]:
    with _DATA_LOCK:
        return _update_vendor_locked(vendor_id, **kwargs)


def _update_vendor_locked(vendor_id: str, **kwargs) -> Optional[dict]:
    from core.quality_regression import route_snapshot, vendor_route_changed

    data = _load_data()
    for v in data["vendors"]:
        if v["id"] == vendor_id:
            previous_route = route_snapshot(v, {})
            for key in ("name", "provider", "api_url", "endpoint_type", "thinking_disabled", "proxy_target", "checkin_url", "checkin_enabled", "browser_checkin_enabled", "browser_checkin_script", "vtype", "archived", "checkin_last", "checkin_log", "access_token_user_id"):
                if key in kwargs:
                    if key == "vtype":
                        v[key] = _normalize_vendor_type(kwargs[key])
                    elif key in ("archived", "checkin_enabled", "browser_checkin_enabled"):
                        v[key] = bool(kwargs[key])
                    elif key == "api_url":
                        v[key] = normalize_api_url(kwargs[key])
                    else:
                        v[key] = kwargs[key]
            if kwargs.get("checkin_enabled") is False:
                v["browser_checkin_enabled"] = False
            elif kwargs.get("browser_checkin_enabled") is True:
                v["checkin_enabled"] = True
            for key in ("availability", "availability_checked_at"):
                if key in kwargs:
                    v[key] = kwargs[key]
            if "tags" in kwargs:
                v["tags"] = _normalize_tags(kwargs["tags"])
            if "headers" in kwargs:
                v["headers"] = _normalize_headers(kwargs["headers"])
            if route_snapshot(v, {}) != previous_route:
                vendor_route_changed(v)
            _save_data_core(data)
            return v
    return None


def update_vendor_availability_bulk(probed: dict, results: dict) -> int:
    """Merge a sweep once, ignoring deleted, retargeted or newer entries."""
    if not results:
        return 0
    with _DATA_LOCK:
        doc = _load_data()
        vendors = list(doc.get('vendors', []))
        changed = 0
        for i, vendor in enumerate(vendors):
            vid = str(vendor.get('id'))
            source, result = probed.get(vid), results.get(vid)
            if not source or not isinstance(result, dict) or not result.get('checked_at'):
                continue
            if any(vendor.get(k) != source.get(k) for k in (
                    'api_url', 'checkin_url', 'proxy_target', 'headers', 'availability_checked_at', 'archived')):
                continue
            vendors[i] = dict(vendor, availability=result, availability_checked_at=result['checked_at'])
            changed += 1
        if changed:
            _save_data_core(dict(doc, vendors=vendors))
        return changed


@_serialized_edit
def delete_vendor(vendor_id: str) -> Optional[dict]:
    data = _load_data()
    removed = None
    for v in data["vendors"]:
        if v["id"] == vendor_id:
            removed = v
            break
    if not removed:
        return None
    data["vendors"] = [v for v in data["vendors"] if v["id"] != vendor_id]
    _save_data(data)
    return removed


def get_keys(vendor_id: str) -> list[dict]:
    v = get_vendor(vendor_id)
    return v.get("keys", []) if v else []


def get_key(vendor_id: str, key_id: str) -> Optional[dict]:
    for k in get_keys(vendor_id):
        if k["id"] == key_id:
            return k
    return None


def list_checkin_accounts(vendor_id: str) -> Optional[list[dict]]:
    vendor = get_vendor(str(vendor_id))
    if not vendor or vendor.get("archived"):
        return None
    return vendor.get("checkin_accounts") or []


def get_checkin_account(vendor_id: str, account_id: str) -> Optional[dict]:
    for account in list_checkin_accounts(vendor_id) or []:
        if str(account.get("id")) == str(account_id):
            return account
    return None


def save_checkin_account(vendor_id: str, account_id: str = "", *, username: str,
                         password: str = "", name: str = "", login=None) -> Optional[dict]:
    """Create/update a login identity. Caller must require an unlocked vault."""
    if not secrets_encryption_enabled() or not secrets_unlocked():
        raise RuntimeError("secrets vault must be enabled and unlocked")
    from datetime import datetime, timezone
    username = str(username or "").strip()[:320]
    if not username:
        raise ValueError("username required")
    with _DATA_LOCK:
        doc = _load_data()
        for vendor in doc.get("vendors") or []:
            if str(vendor.get("id")) != str(vendor_id) or vendor.get("archived"):
                continue
            rows = vendor.setdefault("checkin_accounts", [])
            current = next((row for row in rows if str(row.get("id")) == str(account_id)), None) if account_id else None
            if account_id and current is None:
                raise ValueError("account_not_found")
            previous_username = str(current.get("username") or "") if current else ""
            if not current and login is None:
                raise ValueError("login_configuration_required")
            if login is not None:
                from core.checkin_accounts import validate_login_config
                login = validate_login_config(login, vendor)
            if not current and not password:
                raise ValueError("password required")
            if any(row is not current and str(row.get("username", "")).casefold() == username.casefold()
                   for row in rows):
                raise ValueError("username already exists")
            if current:
                current["username"] = username
                current["name"] = str(name or username).strip()[:120]
                if password:
                    current["password"] = password
                # A changed website username is a different login identity.
                # Never carry today's result from the old identity into it.
                if previous_username and previous_username != username:
                    current["checkin_log"] = {}
                    current.pop("checkin_last", None)
            else:
                import uuid
                current = {"id": uuid.uuid4().hex, "name": str(name or username).strip()[:120],
                           "username": username, "password": password, "checkin_log": {},
                           "enabled": True, "created_at": datetime.now(timezone.utc).isoformat()}
                rows.append(current)
            if login is not None:
                current["login"] = dict(login)
            _save_data(doc)
            return current
    return None


def delete_checkin_account(vendor_id: str, account_id: str) -> bool:
    if secrets_encryption_enabled() and not secrets_unlocked():
        raise RuntimeError("secrets vault must be enabled and unlocked")
    with _DATA_LOCK:
        doc = _load_data()
        for vendor in doc.get("vendors") or []:
            if str(vendor.get("id")) != str(vendor_id):
                continue
            rows = vendor.get("checkin_accounts") or []
            kept = [row for row in rows if str(row.get("id")) != str(account_id)]
            if len(kept) == len(rows):
                return False
            vendor["checkin_accounts"] = kept
            _save_data(doc)
            _invalidate_doc_cache()
            return True
    return False


def _merge_import_checkin_accounts(vendor: dict, incoming: list[dict]) -> tuple[int, int]:
    """Merge explicit supplier login identities without touching API-key history."""
    if not isinstance(incoming, list) or not incoming:
        return 0, 0
    import copy
    import uuid
    from core.checkin_accounts import validate_login_config

    target_rows = vendor.setdefault("checkin_accounts", [])
    added = updated = 0
    for source in incoming:
        if not isinstance(source, dict):
            continue
        username = str(source.get("username") or "").strip()[:320]
        if not username:
            continue
        target = next((row for row in target_rows
                       if str(row.get("username") or "").casefold() == username.casefold()), None)
        password = str(source.get("password") or "")
        login = source.get("login")
        if target is None:
            if not password:
                raise ValueError("checkin account password required for import")
            login = validate_login_config(login or {}, vendor)
            account_id = str(source.get("id") or uuid.uuid4().hex)
            while any(str(row.get("id")) == account_id for row in target_rows):
                account_id = uuid.uuid4().hex
            target_rows.append({
                "id": account_id,
                "name": str(source.get("name") or username).strip()[:120],
                "username": username,
                "password": password,
                "checkin_log": copy.deepcopy(source.get("checkin_log") or {})
                    if isinstance(source.get("checkin_log"), dict) else {},
                "enabled": source.get("enabled") is not False,
                "created_at": str(source.get("created_at") or ""),
                "login": login,
                **({"checkin_last": str(source["checkin_last"])} if source.get("checkin_last") else {}),
            })
            added += 1
            continue
        if source.get("name"):
            target["name"] = str(source["name"]).strip()[:120]
        if login is not None:
            target["login"] = validate_login_config(login, vendor)
        if password:
            target["password"] = password
        if isinstance(source.get("checkin_log"), dict):
            old_log = target.get("checkin_log") if isinstance(target.get("checkin_log"), dict) else {}
            target["checkin_log"] = {**old_log, **copy.deepcopy(source["checkin_log"])}
        if source.get("checkin_last"):
            target["checkin_last"] = str(source["checkin_last"])
        updated += 1
    return added, updated


def record_checkin_account(vendor_id: str, account_id: str, date: str, entry: dict,
                           keep_days: int = 60) -> Optional[dict]:
    """Persist a result for one supplier login identity, never a vendor/key row."""
    if secrets_encryption_enabled() and not secrets_unlocked():
        raise RuntimeError("secrets vault must be enabled and unlocked")
    with _DATA_LOCK:
        doc = _load_data()
        for vendor in doc.get("vendors") or []:
            if str(vendor.get("id")) != str(vendor_id):
                continue
            for account in vendor.get("checkin_accounts") or []:
                if str(account.get("id")) != str(account_id):
                    continue
                log = account.get("checkin_log") if isinstance(account.get("checkin_log"), dict) else {}
                log[str(date)] = {
                    "status": str(entry.get("status") or ""),
                    "reward": entry.get("reward"),
                    "error": str(entry.get("error") or "")[:300],
                    "ts": entry.get("ts") or "",
                    "method": entry.get("method") if entry.get("method") in
                        ("api", "browser", "browser_script", "browser_account") else "unknown",
                }
                if len(log) > keep_days:
                    for old in sorted(log)[:-keep_days]:
                        log.pop(old, None)
                account["checkin_log"] = log
                if entry.get("status") in ("success", "done"):
                    account["checkin_last"] = str(date)
                _save_data(doc)
                _invalidate_doc_cache()
                return account
    return None


def _norm_secret(s: str) -> str:
    return (s or "").strip()


def suggest_key_name(api_key: str, length: int = 10) -> str:
    """Default display name from API key prefix (reverse-import / missing name)."""
    s = _norm_secret(api_key)
    if not s:
        return "key"
    n = max(4, min(int(length or 10), 24))
    return s[:n]


def find_key_by_secret(vendor: dict, api_key: str) -> Optional[dict]:
    """Find key on a vendor by exact API secret (trimmed)."""
    want = _norm_secret(api_key)
    if not want:
        return None
    for k in vendor.get("keys") or []:
        if _norm_secret(k.get("api_key", "")) == want:
            return k
    return None


def find_key_anywhere(api_key: str) -> Optional[tuple]:
    """Find (vendor, key) anywhere in the system by API secret.

    Used by reverse-import so the same secret is never imported twice,
    even under a different vendor name.
    """
    want = _norm_secret(api_key)
    if not want:
        return None
    for v in get_vendors():
        k = find_key_by_secret(v, want)
        if k:
            return v, k
    return None


def find_vendor_by_url(api_url: str, *, endpoint_type=None) -> Optional[dict]:
    """Match vendor by normalized API URL (with/without trailing /v1)."""
    want = vendor_url_merge_key(api_url or "")
    if not want:
        return None
    from core.endpoints import EXTENSION_BUCKETS
    for v in get_vendors():
        if endpoint_type is not None and EXTENSION_BUCKETS.get(endpoint_type) != EXTENSION_BUCKETS.get(v.get('endpoint_type')):
            continue
        if vendor_url_merge_key(v.get("api_url") or "") == want:
            return v
    return None


def find_vendor_for_import(provider: str, api_url: str = "", name: str = "") -> Optional[dict]:
    """Match an existing vendor for import / reverse-import.

    Priority: normalized URL → exact provider (only if unique) → name.
    URL-first prevents same-host /v1 vs bare duplicates and wrong provider collapse.
    """
    provider = (provider or "").strip()
    api_url = (api_url or "").rstrip("/")
    name_l = (name or "").strip().lower()
    vendors = get_vendors()

    # 1) normalized URL (primary — same rule as merge-urls)
    if api_url:
        hit = find_vendor_by_url(api_url)
        if hit:
            return hit
        # loose fallback for partial paths
        for v in vendors:
            vu = (v.get("api_url") or "").rstrip("/")
            if vu and (vu == api_url or vu.endswith(api_url) or api_url.endswith(vu)):
                return v

    # 2) provider only when unique among vendors (avoid collapsing multi-URL openai clones)
    if provider:
        matches = [v for v in vendors if (v.get("provider") or "") == provider]
        if not matches:
            matches = [v for v in vendors if (v.get("provider") or "").lower() == provider.lower()]
        if len(matches) == 1:
            return matches[0]

    # 3) name match
    if name_l:
        for v in vendors:
            if (v.get("name") or "").strip().lower() == name_l:
                return v
    return None


@_serialized_edit
def add_key(vendor_id: str, name: str, api_key: str, *, allow_duplicate: bool = False, notes: str = "") -> Optional[dict]:
    """Add a key. By default skips if the same api_key already exists on this vendor.

    Returns existing key (with `_existing`: True) when deduped, or new entry, or None.
    """
    from core.quality_regression import rotate_route

    data = _load_data()
    for v in data["vendors"]:
        if v["id"] != vendor_id:
            continue
        if not allow_duplicate:
            existing = find_key_by_secret(v, api_key)
            if existing:
                out = dict(existing)
                out["_existing"] = True
                return out
        entry = {
            "id": _next_id(v.get("keys", [])),
            "name": name,
            "api_key": api_key,
            "enabled": True,
            "notes": str(notes or "")[:500],
        }
        rotate_route(entry)
        v.setdefault("keys", []).append(entry)
        _save_data(data)
        return entry
    return None


def batch_import_entries(entries: list) -> dict:
    """Fast bulk import: single data load + single save. No health / no backend sync.

    Returns {created, errors, focus_vendor_id, pending_health}.
    Each created item may include pending_health=True for newly added keys.
    """
    from core.endpoints import EXTENSION_BUCKETS, pinned_openai_endpoint
    from core.quality_regression import rotate_route, route_snapshot, vendor_route_changed

    def contract(v):
        return EXTENSION_BUCKETS.get(v.get('endpoint_type')) or pinned_openai_endpoint(v)

    created: list = []
    errors: list = []
    if not entries:
        return {
            "created": created,
            "errors": errors,
            "focus_vendor_id": "",
            "pending_health": 0,
        }

    with _DATA_LOCK:
        data = _load_data()
        vendors = data.setdefault("vendors", [])

        # Indexes for O(1) dedupe within this batch + against existing data
        secret_index: dict[str, tuple] = {}
        url_index: dict[tuple[str, str], dict] = {}
        used_names: set[str] = set()
        for v in vendors:
            used_names.add((v.get("name") or "").strip().lower())
            uk = vendor_url_merge_key(v.get("api_url") or "")
            if uk:
                url_index.setdefault((uk, contract(v)), v)
            for k in v.get("keys") or []:
                sec = _norm_secret(k.get("api_key") or "")
                if sec and sec not in secret_index:
                    secret_index[sec] = (v, k)

        for entry in entries or []:
            provider = (entry.get("provider") or "custom").strip() or "custom"
            api_url = (entry.get("api_url") or "").strip().rstrip("/")
            api_key = (entry.get("api_key") or "").strip()
            name = (entry.get("name") or "").strip() or (
                f"key-{(api_key[-4:] if len(api_key) >= 4 else api_key)}" if api_key else "key"
            )
            endpoint_type = (entry.get("endpoint_type") or "openai").strip().lower() or "openai"
            if endpoint_type not in ("openai", "openai_chat", "openai_responses", "anthropic", *EXTENSION_BUCKETS):
                endpoint_type = "anthropic" if (
                    "/anthropic" in api_url.lower() or "api.anthropic.com" in api_url.lower()
                ) else "openai"
            entry_vtype = _normalize_vendor_type(entry.get("type") or entry.get("vtype"))
            vendor_name = (entry.get("vendor_name") or entry.get("vendor") or "").strip()

            if not api_key or not api_url:
                errors.append({
                    "entry": vendor_name or name or provider,
                    "error": "api_url and api_key are required",
                })
                continue

            secret = _norm_secret(api_key)
            hit = secret_index.get(secret) if secret else None
            if hit:
                ev, ek = hit
                created.append({
                    "vendor": (ev or {}).get("name") or vendor_name or provider,
                    "key": (ek or {}).get("name") or name,
                    "vendor_id": (ev or {}).get("id"),
                    "key_id": (ek or {}).get("id"),
                    "api_key": api_key[:8] + "...",
                    "skipped": True,
                    "reason": "duplicate_secret",
                    "existing_vendor": (ev or {}).get("name"),
                    "existing_key": (ek or {}).get("name"),
                })
                continue

            uk = vendor_url_merge_key(api_url)
            url_slot = (uk, contract({'endpoint_type': endpoint_type}))
            vendor = url_index.get(url_slot) if uk else None
            if not vendor:
                base_name = vendor_name
                if not base_name:
                    try:
                        from core.batch_import import smart_vendor_name_from_url
                        base_name = smart_vendor_name_from_url(api_url) or provider.replace("-", " ").title() or "Provider"
                    except Exception:
                        base_name = provider.replace("-", " ").title() or "Provider"
                final_name = base_name
                n = 2
                while final_name.lower() in used_names:
                    final_name = f"{base_name}-{n}"
                    n += 1
                used_names.add(final_name.lower())
                vendor = {
                    "id": _next_id(vendors),
                    "name": final_name,
                    "provider": provider,
                    "api_url": api_url,
                    "endpoint_type": endpoint_type,
                    "thinking_disabled": False,
                    "proxy_target": "",
                    "checkin_url": "",
                    "tags": [],
                    "vtype": _normalize_vendor_type(entry_vtype or entry.get("type")),
                    "archived": False,
                    "keys": [],
                }
                rotate_route(vendor)
                vendors.append(vendor)
                if uk:
                    url_index[url_slot] = vendor
            else:
                # light in-place updates (no extra disk write)
                previous_route = route_snapshot(vendor, {})
                if vendor_name and vendor_name != vendor.get("name"):
                    low = vendor_name.lower()
                    if low not in used_names or low == (vendor.get("name") or "").lower():
                        used_names.discard((vendor.get("name") or "").lower())
                        used_names.add(low)
                        vendor["name"] = vendor_name
                if provider and provider != vendor.get("provider"):
                    vendor["provider"] = provider
                if endpoint_type and endpoint_type != vendor.get("endpoint_type"):
                    vendor["endpoint_type"] = endpoint_type
                if route_snapshot(vendor, {}) != previous_route:
                    vendor_route_changed(vendor)

            key_entry = {
                "id": _next_id(vendor.get("keys") or []),
                "name": name,
                "api_key": api_key,
                "enabled": True,
                "notes": "",
            }
            rotate_route(key_entry)
            vendor.setdefault("keys", []).append(key_entry)
            if secret:
                secret_index[secret] = (vendor, key_entry)
            created.append({
                "vendor": vendor.get("name"),
                "key": name,
                "vendor_id": vendor.get("id"),
                "key_id": key_entry.get("id"),
                "api_key": api_key[:8] + "...",
                "healthy": None,
                "pending_health": True,
            })

        _save_data(data)

    focus_vendor_id = ""
    for c in reversed(created):
        if c.get("skipped"):
            continue
        if c.get("vendor_id") is not None and str(c.get("vendor_id")) != "":
            focus_vendor_id = str(c["vendor_id"])
            break
    if not focus_vendor_id:
        for c in reversed(created):
            if c.get("vendor_id") is not None and str(c.get("vendor_id")) != "":
                focus_vendor_id = str(c["vendor_id"])
                break

    pending = sum(1 for c in created if c.get("pending_health"))
    return {
        "created": created,
        "errors": errors,
        "focus_vendor_id": focus_vendor_id,
        "pending_health": pending,
    }


_KEY_FIELDS = (
    "name", "api_key", "enabled", "models", "default_model",
    "check_model",  # primary model for health / scheduled checks; empty = auto (legacy single)
    "check_models",  # multiple primary models for health checks; empty = auto
    "disabled_models", "sync_models", "model_health", "endpoint_capabilities", "model_metadata", "quality_scores", "notes", "role",
    "archived",
    "skip_health_monitoring",  # bool, default False — opt this key out of global health monitoring
    "fetch_models",  # bool, default True; False uses this key's manual inventory
    "model_aliases",  # model ID -> display name, scoped to this key
    "access_token",  # optional system token used only for relay balance lookups (New API / One API)
    "access_token_user_id",  # New-Api-User header for sites that scope the token to a user
)

# role: "" | "primary" | "backup"


def _normalize_role(role) -> str:
    r = str(role or "").strip().lower()
    if r in ("primary", "backup"):
        return r
    return ""


def model_id_of(m) -> str:
    if isinstance(m, dict):
        return str(m.get("id") or m.get("name") or m.get("model") or "")
    return str(m or "")


def list_model_ids(key: dict) -> list[str]:
    out, seen = [], set()
    for m in key.get("models") or []:
        mid = model_id_of(m)
        if mid and mid not in seen:
            seen.add(mid)
            out.append(mid)
    dm = key.get("default_model") or ""
    if dm and dm not in seen and key.get("fetch_models") is not False:
        out.append(str(dm))
    return out


def get_enabled_models(key: dict) -> list[str]:
    """Models that should be synced; explicit sync_models wins over disabled flags.

    A key with ``skip_health_monitoring`` is not probed by health checks, so the
    ``disabled_models`` flags those checks wrote must not keep its inventory out
    of engines: the whole fetched model list is usable. An explicit
    ``sync_models`` selection is still honoured (that is a user choice, not a
    health verdict).
    """
    ids = list_model_ids(key)
    if not ids:
        return []
    selected = key.get("sync_models")
    if key.get("skip_health_monitoring"):
        if isinstance(selected, list):
            wanted = {model_id_of(m) for m in selected}
            return [m for m in ids if m in wanted]
        return ids
    disabled = set(key.get("disabled_models") or [])
    if isinstance(selected, list):
        wanted = {model_id_of(m) for m in selected}
        return [m for m in ids if m in wanted and m not in disabled]
    return [m for m in ids if m not in disabled]


def get_sync_models(key: dict) -> list[str]:
    """Return the explicit sync selection, or all enabled inventory models."""
    return get_enabled_models(key)


def has_explicit_sync_models(key: dict) -> bool:
    return isinstance(key.get("sync_models"), list)


def get_check_models(key: dict) -> list[str]:
    """Return the primary models that a KEY health check must probe.

    Priority:
    1. ``check_models`` (list) if set → probe all of them
    2. ``check_model`` (legacy single string) if set → probe that one
    3. otherwise → [] (auto: use fallback ordering)
    """
    cms = key.get("check_models")
    if isinstance(cms, list):
        out = [model_id_of(m) for m in cms if model_id_of(m)]
        if out:
            return list(dict.fromkeys(out))
    legacy = str(key.get("check_model") or "").strip()
    return [legacy] if legacy else []


def get_model_endpoint_capabilities(key: dict, model: str = "") -> dict:
    """Return model endpoint capability records stored on a key.

    The value is intentionally a copy: callers can inspect it without
    mutating the in-memory data returned by ``get_vendors``.  Missing records
    are normal for keys created before model-level endpoint detection existed.
    """
    raw = key.get("endpoint_capabilities") if isinstance(key, dict) else None
    if not isinstance(raw, dict):
        return {}
    if model:
        value = raw.get(str(model))
        return dict(value) if isinstance(value, dict) else {}
    return {
        str(mid): dict(value)
        for mid, value in raw.items()
        if isinstance(value, dict)
    }


def update_model_endpoint_capabilities(
    vendor_id: str,
    key_id: str,
    model: str,
    *,
    mode: str = None,
    selected=None,
    detected=None,
    checks=None,
) -> Optional[dict]:
    """Patch one model's endpoint capability state and persist it."""
    with _DATA_LOCK:
        return _update_model_endpoint_capabilities_locked(vendor_id, key_id, model, mode, selected, detected, checks)


def _update_model_endpoint_capabilities_locked(vendor_id, key_id, model, mode, selected, detected, checks):
    data = _load_data()
    for vendor in data.get("vendors") or []:
        if str(vendor.get("id")) != str(vendor_id):
            continue
        for key in vendor.get("keys") or []:
            if str(key.get("id")) != str(key_id):
                continue
            mid = str(model or "").strip()
            if not mid:
                return key
            caps = key.get("endpoint_capabilities") or {}
            previous = caps.get(mid) if isinstance(caps.get(mid), dict) else {}
            state = dict(previous)
            if mode is not None:
                state["mode"] = "manual" if str(mode).lower() == "manual" else "auto"
            if selected is not None:
                state["selected"] = list(selected or [])
            if detected is not None:
                state["detected"] = list(detected or [])
            if checks is not None:
                state["checks"] = dict(checks or {})
            state.setdefault("mode", "auto")
            state.setdefault("selected", [])
            state.setdefault("detected", [])
            state.setdefault("checks", {})
            state["checked_at"] = state.get("checked_at") or ""
            _apply_key_fields(key, {"endpoint_capabilities": {mid: state}}, vendor)
            _save_data_core(data)
            return key
    return None


@_serialized_edit
def set_model_enabled(vendor_id: str, key_id: str, model: str, enabled: bool) -> Optional[dict]:
    data = _load_data()
    for v in data["vendors"]:
        if v["id"] != vendor_id:
            continue
        for k in v["keys"]:
            if k["id"] != key_id:
                continue
            disabled = list(k.get("disabled_models") or [])
            all_models = list_model_ids(k)
            selected = k.get("sync_models")
            if enabled:
                disabled = [m for m in disabled if m != model]
                if isinstance(selected, list):
                    if model not in selected:
                        selected.append(model)
                    if set(selected) == set(all_models) and not disabled:
                        selected = None
            elif isinstance(selected, list):
                selected = [mid for mid in selected if mid != model]
            elif model not in disabled:
                disabled.append(model)
            if not enabled and not isinstance(selected, list):
                # First deselection switches the key to explicit-selection
                # mode; subsequent toggles edit that selection directly.
                selected = [mid for mid in all_models if mid != model]
            k["disabled_models"] = disabled
            if isinstance(selected, list):
                k["sync_models"] = [mid for mid in all_models if mid in set(selected)]
            elif selected is None:
                k.pop("sync_models", None)
            _save_data(data)
            return k
    return None


def _apply_key_fields(k: dict, kwargs: dict, vendor: dict) -> None:
    from core.quality_regression import invalidate, rotate_route

    previous_secret = k.get("api_key")
    previous = dict(k) if {"endpoint_capabilities", "model_health"}.intersection(kwargs) else None
    replace_model_maps = bool(kwargs.get("_replace_model_state"))
    for key in _KEY_FIELDS:
        if key not in kwargs:
            continue
        val = kwargs[key]
        if key == "notes":
            val = str(val or "")[:500]
        elif key in ("skip_health_monitoring", "fetch_models"):
            val = bool(val)
        elif key == "model_aliases":
            # Patch individual aliases without losing edits to other models.
            aliases = dict(k.get(key) or {})
            for mid, alias in (val or {}).items():
                mid, alias = str(mid).strip(), str(alias or "").strip()
                if alias:
                    aliases[mid] = alias
                else:
                    aliases.pop(mid, None)
            val = aliases
        elif key in ("access_token", "access_token_user_id"):
            val = str(val or "").strip()
        elif key == "sync_models":
            if val is not None and not isinstance(val, list):
                val = []
            if isinstance(val, list):
                val = list(dict.fromkeys(model_id_of(m) for m in val if model_id_of(m)))
        elif key == "check_models":
            if val is not None and not isinstance(val, list):
                val = []
            if isinstance(val, list):
                val = list(dict.fromkeys(model_id_of(m) for m in val if model_id_of(m)))
        elif key == "role":
            val = _normalize_role(val)
        elif key in ("endpoint_capabilities", "model_health", "model_metadata", "quality_scores") and isinstance(val, dict):
            # Merge maps so bulk health can patch only probed models without
            # wiping the rest of the inventory classification/history.
            # Explicit empty dict still clears (used when key-level probe fails).
            if replace_model_maps:
                k[key] = dict(val)
            elif not val:
                k[key] = {}
            else:
                cur = k.get(key) if isinstance(k.get(key), dict) else {}
                merged = dict(cur)
                for mid, rec in val.items():
                    if rec is None:
                        merged.pop(str(mid), None)
                    elif isinstance(rec, dict):
                        merged[str(mid)] = dict(rec)
                    else:
                        merged[str(mid)] = rec
                k[key] = merged
            continue
        k[key] = val
    if k.get("api_key") != previous_secret:
        rotate_route(k)
        invalidate(k)
    if previous is not None:
        _update_quality_endpoint_revisions(vendor, k, previous)


def _update_quality_endpoint_revisions(vendor, key, previous):
    from core.endpoints import expand_endpoint_values
    from core.model_quality import quality_endpoint
    from core.quality_regression import endpoint_changed

    old, new = (entry.get("endpoint_capabilities") or {} for entry in (previous, key))
    old_health, new_health = (entry.get("model_health") or {} for entry in (previous, key))
    last_endpoints = dict(key.get("_quality_verified_endpoints") or {})
    for mid in old.keys() | new.keys():
        if old.get(mid) == new.get(mid) and old_health.get(mid) == new_health.get(mid):
            continue
        before, after = old.get(mid) or {}, new.get(mid) or {}
        def manual_signature(state):
            if str(state.get("mode") or "").lower() == "manual":
                return frozenset(expand_endpoint_values(state.get("selected")))
        if manual_signature(before) != manual_signature(after):
            endpoint_changed(key, mid)
            last_endpoints.pop(mid, None)
            continue
        current = dict(key, enabled=True, disabled_models=[])
        endpoint = quality_endpoint(vendor, current, mid)
        if not endpoint:
            # Availability alone doesn't invalidate the last verified protocol.
            continue
        last = last_endpoints.get(mid)
        if last is None:
            prior = dict(previous, enabled=True, disabled_models=[])
            last = quality_endpoint(vendor, prior, mid)
            last = last or ((previous.get("quality_scores") or {}).get(mid) or {}).get("endpoint")
        if last and last != endpoint:
            endpoint_changed(key, mid)
        last_endpoints[mid] = endpoint
    if last_endpoints or "_quality_verified_endpoints" in key:
        key["_quality_verified_endpoints"] = last_endpoints


@_serialized_edit
def promote_key(vendor_id: str, key_id: str, *, demote_others: bool = True) -> Optional[dict]:
    """Mark key as primary; optionally demote other primaries on same vendor to backup."""
    data = _load_data()
    target = None
    for v in data["vendors"]:
        if v["id"] != vendor_id:
            continue
        for k in v.get("keys") or []:
            if k["id"] == key_id:
                target = k
                break
        if not target:
            return None
        for k in v.get("keys") or []:
            if k["id"] == key_id:
                k["role"] = "primary"
                k["enabled"] = True
            elif demote_others and _normalize_role(k.get("role")) == "primary":
                k["role"] = "backup"
        _save_data(data)
        return target
    return None


@_serialized_edit
def failover_primary(vendor_id: str, failed_key_id: str) -> Optional[dict]:
    """If failed key is primary, promote first enabled backup on same vendor.

    Returns the newly promoted key, or None if no failover performed.
    """
    data = _load_data()
    for v in data["vendors"]:
        if v["id"] != vendor_id:
            continue
        keys = v.get("keys") or []
        failed = next((k for k in keys if k.get("id") == failed_key_id), None)
        if not failed or _normalize_role(failed.get("role")) != "primary":
            return None
        # pick first backup that is enabled or any backup
        backups = [
            k for k in keys
            if k.get("id") != failed_key_id and _normalize_role(k.get("role")) == "backup"
        ]
        if not backups:
            # fall back: any other enabled key
            backups = [k for k in keys if k.get("id") != failed_key_id]
        if not backups:
            return None
        # prefer already-enabled backups
        backups.sort(key=lambda k: (0 if k.get("enabled") is not False else 1, str(k.get("id"))))
        chosen = backups[0]
        failed["role"] = "backup"
        failed["enabled"] = False
        chosen["role"] = "primary"
        chosen["enabled"] = True
        _save_data(data)
        return chosen
    return None


def update_key(vendor_id: str, key_id: str, **kwargs) -> Optional[dict]:
    with _DATA_LOCK:
        data = _load_data()
        for v in data["vendors"]:
            if v["id"] == vendor_id:
                for k in v["keys"]:
                    if k["id"] == key_id:
                        _apply_key_fields(k, kwargs, v)
                        _save_data_core(data)
                        return k
    return None


def update_key_data(vendor_id: str, key_id: str, **kwargs) -> Optional[dict]:
    with _DATA_LOCK:
        data = _load_data()
        for v in data["vendors"]:
            if v["id"] == vendor_id:
                for k in v["keys"]:
                    if k["id"] == key_id:
                        _apply_key_fields(k, kwargs, v)
                        _save_data_core(data)
                        return k
    return None


def update_keys_data_bulk(items: list[dict]) -> int:
    """Apply many key updates with one document read and one SQLite write."""
    if not items:
        return 0
    pending = {
        (str(item.get("vendor_id") or ""), str(item.get("key_id") or "")): item.get("updates") or {}
        for item in items
    }
    changed = 0
    with _DATA_LOCK:
        data = _load_data()
        for vendor in data.get("vendors") or []:
            vendor_id = str(vendor.get("id") or "")
            for key in vendor.get("keys") or []:
                updates = pending.get((vendor_id, str(key.get("id") or "")))
                if updates is None:
                    continue
                _apply_key_fields(key, updates, vendor)
                changed += 1
        if changed:
            _save_data_core(data)
    return changed


def _merge_quality_report(record, previous, snapshot):
    from core.quality_regression import advance, route_marker

    history = previous.get("history")
    history = [item for item in history[-4:] if isinstance(item, dict)] if isinstance(history, list) else []
    if previous.get("checked_at"):
        history.append({k: previous.get(k) for k in (
            "score", "status", "profile", "repeats", "suite_id", "benchmark_version", "checked_at",
            "correct", "total", "reliability", "p50_latency_ms", "p95_latency_ms", "endpoint",
            "estimated_cost_usd", "dimensions", "job_id")})
    state, regression = advance(record, previous, route_marker(snapshot, create=True))
    return dict(record, history=history, _regression_state=state, regression=regression)


def update_model_quality_score(vendor_id: str, key_id: str, model_id: str, record: dict, snapshot) -> Optional[dict]:
    """Merge one report with the latest baseline and history under the same lock."""
    from core.model_quality import quality_comparison_endpoint, quality_request_settings
    from core.quality_regression import evaluation_snapshot, report_is_older

    with _DATA_LOCK:
        data = _load_data()
        for vendor in data.get("vendors") or []:
            if str(vendor.get("id")) != str(vendor_id):
                continue
            for key in vendor.get("keys") or []:
                if str(key.get("id")) != str(key_id):
                    continue
                if (vendor.get("archived") or key.get("archived") or key.get("enabled") is False
                        or evaluation_snapshot(vendor, key, model_id) != snapshot or model_id not in list_model_ids(key)):
                    return None
                endpoint = quality_comparison_endpoint(vendor, key, model_id, record.get("endpoint"))
                if endpoint != record.get("endpoint") or quality_request_settings(endpoint) != record.get("settings"):
                    return None
                scores = dict(key.get("quality_scores") or {})
                previous = scores.get(str(model_id))
                previous = previous if isinstance(previous, dict) else {}
                if report_is_older(record, previous):
                    return None
                merged = _merge_quality_report(record, previous, snapshot)
                scores[str(model_id)] = merged
                key["quality_scores"] = scores
                key["_quality_verified_endpoints"] = dict(key.get("_quality_verified_endpoints") or {})
                key["_quality_verified_endpoints"][model_id] = endpoint
                _save_data_core(data)
                return merged
    return None


@_serialized_edit
def delete_key(vendor_id: str, key_id: str) -> Optional[dict]:
    data = _load_data()
    for v in data["vendors"]:
        if v["id"] == vendor_id:
            removed = None
            for k in v["keys"]:
                if k["id"] == key_id:
                    removed = k
                    break
            if removed:
                v["keys"] = [k for k in v["keys"] if k["id"] != key_id]
                _save_data(data)
                return removed
    return None


def get_settings() -> dict:
    return _load_data().get("settings", {})


def get_data_recovery_notice() -> Optional[dict]:
    """Return unacked data recovery notice, or None."""
    rec = (get_settings() or {}).get("data_recovery")
    if not isinstance(rec, dict) or rec.get("acked"):
        return None
    return dict(rec)


@_serialized_edit
def ack_data_recovery() -> dict:
    """Mark recovery notice as acknowledged."""
    data = _load_data()
    settings = data.setdefault("settings", {})
    rec = settings.get("data_recovery")
    if isinstance(rec, dict):
        rec = dict(rec)
        rec["acked"] = True
        settings["data_recovery"] = rec
        _save_data(data)
        return rec
    return {}


_SETTINGS_KEYS = (
    "check_interval_seconds",
    "health_check_enabled",  # bool, default False — optional scheduled health checks
    "health_auto_disable",   # bool, default False — auto-disable keys on failed health check
    "health_network_retries",  # int, default 3 — max attempts on network/SSL/timeout failures
    "health_fail_streak",    # int, default 3 — consecutive fails before slow interval
    "health_ok_streak",      # int, default 3 — consecutive oks before slow interval
    "health_fail_interval_seconds",  # int, default 7200 — interval after fail streak
    "health_ok_interval_seconds",    # int, default 3600 — interval after ok streak
    "access_token",          # str, empty = no auth
    "onboarding_done",       # bool
    "read_only",             # bool, default False — block mutating APIs except settings/auth
    "health_auto_failover",  # bool, default False — promote backup when primary fails check
    "health_archive_streak_days",  # int, default 10 — consecutive fail days before key auto-archive
    "pricing",              # dict model -> {input,output} USD/1M
    "budget_daily_cost",    # float USD, 0 = off
    "budget_monthly_cost",  # float USD, 0 = off
    "budget_daily_tokens",  # int, 0 = off
    "budget_monthly_tokens",# int, 0 = off
    "budget_action",        # "" | "alert" | "read_only" | "disable_keys"
    "budget_enforced_at",   # iso timestamp of last enforcement
    "encrypt_keys_at_rest",  # bool — field-level encryption for api_key / access_token / downstream
    "secrets_kdf",           # {salt, iterations, verifier} — no password stored
    "gateway",
    "last_push",
    "usage_imported_at",
    "data_recovery",  # one-shot notice after corrupt data.json restore
    # ── Outbound notifications (core/notify.py) ──
    "notify_enabled",           # bool, default False
    "notify_channel_feishu",    # str — Feishu bot webhook URL
    "notify_channel_slack",     # str — Slack incoming webhook URL
    "notify_channel_webhook",   # str — any JSON endpoint
    "notify_events",            # list[str] — subscribed event names
    "notify_quiet_hours",       # str "23:00-08:00", "" = off
    "notify_min_interval_minutes",  # int, default 60 — per-event rate limit
)

# ── At-rest secrets vault (in-memory master key) ──────────

_MASTER_KEY: Optional[bytes] = None
_VAULT_LOCK = threading.RLock()


def secrets_encryption_enabled(settings: Optional[dict] = None) -> bool:
    s = settings if settings is not None else ((_load_data_raw_settings() or {}))
    return bool((s or {}).get("encrypt_keys_at_rest"))


def _load_data_raw_settings() -> dict:
    """Read settings without full hydrate (avoid recursion)."""
    try:
        return (_load_sqlite_document().get("settings") or {})
    except Exception:
        pass
    return {}


def secrets_unlocked() -> bool:
    with _VAULT_LOCK:
        return _MASTER_KEY is not None and len(_MASTER_KEY) >= 16


def secrets_status() -> dict:
    raw_settings = _load_data_raw_settings()
    enabled = bool(raw_settings.get("encrypt_keys_at_rest"))
    kdf = raw_settings.get("secrets_kdf") if isinstance(raw_settings.get("secrets_kdf"), dict) else {}
    return {
        "encrypt_keys_at_rest": enabled,
        "unlocked": secrets_unlocked() if enabled else True,
        "has_kdf": bool(kdf.get("salt") and kdf.get("verifier")),
        "locked": bool(enabled and not secrets_unlocked()),
    }


def _try_env_unlock(settings: dict) -> None:
    """Auto-unlock from AI_SWITCH_SECRETS_PASSWORD when encryption is on."""
    global _MASTER_KEY
    if not bool(settings.get("encrypt_keys_at_rest")):
        return
    if secrets_unlocked():
        return
    pw = (os.environ.get("AI_SWITCH_SECRETS_PASSWORD") or "").strip()
    if not pw:
        return
    try:
        unlock_secrets(pw)
    except Exception as e:
        log.warning("AI_SWITCH_SECRETS_PASSWORD unlock failed: %s", e)


def unlock_secrets(password: str) -> dict:
    """Derive master key from password and keep in process memory."""
    global _MASTER_KEY
    from core.crypto_secrets import (
        derive_master_key,
        generate_salt,
        make_verifier,
        verify_master_key,
    )
    from core.crypto_backup import _b64d, _b64e

    password = (password or "").strip()
    if not password:
        raise ValueError("password required")
    with _DATA_LOCK:
        data = _load_sqlite_document()
        if not isinstance(data, dict):
            data = dict(_DEFAULT_DATA)
        settings = data.setdefault("settings", {})
        kdf = settings.get("secrets_kdf") if isinstance(settings.get("secrets_kdf"), dict) else {}
        if kdf.get("salt") and kdf.get("verifier"):
            salt = _b64d(str(kdf["salt"]))
            iterations = int(kdf.get("iterations") or 200_000)
            key = derive_master_key(password, salt, iterations)
            if not verify_master_key(key, str(kdf["verifier"])):
                raise ValueError("wrong password")
        else:
            salt = generate_salt()
            iterations = 200_000
            key = derive_master_key(password, salt, iterations)
            settings["secrets_kdf"] = {
                "salt": _b64e(salt),
                "iterations": iterations,
                "verifier": make_verifier(key),
            }
            _save_data_core_plain(data)
        with _VAULT_LOCK:
            _MASTER_KEY = key
        _invalidate_doc_cache()
    return secrets_status()


def lock_secrets() -> dict:
    global _MASTER_KEY
    with _VAULT_LOCK:
        _MASTER_KEY = None
    # Do not leave decrypted login passwords in the process-local document
    # cache after the vault is locked.
    _invalidate_doc_cache()
    return secrets_status()


def _master_key() -> Optional[bytes]:
    with _VAULT_LOCK:
        return _MASTER_KEY


def _save_data_core_plain(data: dict) -> None:
    """Internal save without re-entering encrypt prepare (for kdf bootstrap)."""
    if not isinstance(data, dict):
        raise TypeError("data must be a dict")
    if "usage" in data:
        data = dict(data)
        data.pop("usage", None)
    _save_sqlite_document(data)


def _walk_encrypt_secrets(data: dict, master: bytes) -> dict:
    from core.crypto_secrets import encrypt_if_needed, is_encrypted_secret
    out = dict(data)
    # vendors keys
    vendors = []
    for v in out.get("vendors") or []:
        if not isinstance(v, dict):
            vendors.append(v)
            continue
        nv = dict(v)
        keys = []
        for k in nv.get("keys") or []:
            if not isinstance(k, dict):
                keys.append(k)
                continue
            nk = dict(k)
            ak = nk.get("api_key") or ""
            if ak and not is_encrypted_secret(ak):
                nk["api_key"] = encrypt_if_needed(ak, master, True)
            keys.append(nk)
        nv["keys"] = keys
        accounts = []
        for account in nv.get("checkin_accounts") or []:
            if not isinstance(account, dict):
                accounts.append(account)
                continue
            na = dict(account)
            password = str(na.get("password") or "")
            if password and not is_encrypted_secret(password):
                na["password"] = encrypt_if_needed(password, master, True)
            accounts.append(na)
        if "checkin_accounts" in nv:
            nv["checkin_accounts"] = accounts
        vendors.append(nv)
    out["vendors"] = vendors
    # settings access_token
    settings = dict(out.get("settings") or {})
    tok = settings.get("access_token") or ""
    if tok and not is_encrypted_secret(str(tok)):
        settings["access_token"] = encrypt_if_needed(str(tok), master, True)
    out["settings"] = settings
    # downstream
    dkeys = []
    for d in out.get("downstream_keys") or []:
        if not isinstance(d, dict):
            dkeys.append(d)
            continue
        nd = dict(d)
        ak = nd.get("api_key") or ""
        if ak and not is_encrypted_secret(str(ak)):
            nd["api_key"] = encrypt_if_needed(str(ak), master, True)
        dkeys.append(nd)
    if "downstream_keys" in out or dkeys:
        out["downstream_keys"] = dkeys
    return out


def _walk_decrypt_secrets(data: dict, master: Optional[bytes]) -> dict:
    from core.crypto_secrets import decrypt_if_needed, is_encrypted_secret
    out = dict(data)
    vendors = []
    for v in out.get("vendors") or []:
        if not isinstance(v, dict):
            vendors.append(v)
            continue
        nv = dict(v)
        keys = []
        for k in nv.get("keys") or []:
            if not isinstance(k, dict):
                keys.append(k)
                continue
            nk = dict(k)
            ak = nk.get("api_key") or ""
            if is_encrypted_secret(str(ak)):
                if not master:
                    nk["api_key"] = ""
                    nk["_secrets_locked"] = True
                else:
                    try:
                        nk["api_key"] = decrypt_if_needed(str(ak), master)
                    except Exception:
                        nk["api_key"] = ""
                        nk["_secrets_locked"] = True
            keys.append(nk)
        nv["keys"] = keys
        accounts = []
        for account in nv.get("checkin_accounts") or []:
            if not isinstance(account, dict):
                accounts.append(account)
                continue
            na = dict(account)
            password = str(na.get("password") or "")
            if is_encrypted_secret(password):
                if not master:
                    na["password"] = ""
                    na["_secrets_locked"] = True
                else:
                    try:
                        na["password"] = decrypt_if_needed(password, master)
                    except Exception:
                        na["password"] = ""
                        na["_secrets_locked"] = True
            accounts.append(na)
        if "checkin_accounts" in nv:
            nv["checkin_accounts"] = accounts
        vendors.append(nv)
    out["vendors"] = vendors
    settings = dict(out.get("settings") or {})
    tok = settings.get("access_token") or ""
    if is_encrypted_secret(str(tok)):
        if master:
            try:
                settings["access_token"] = decrypt_if_needed(str(tok), master)
            except Exception:
                settings["access_token"] = ""
        else:
            settings["access_token"] = ""
    out["settings"] = settings
    dkeys = []
    for d in out.get("downstream_keys") or []:
        if not isinstance(d, dict):
            dkeys.append(d)
            continue
        nd = dict(d)
        ak = nd.get("api_key") or ""
        if is_encrypted_secret(str(ak)):
            if master:
                try:
                    nd["api_key"] = decrypt_if_needed(str(ak), master)
                except Exception:
                    nd["api_key"] = ""
                    nd["_secrets_locked"] = True
            else:
                nd["api_key"] = ""
                nd["_secrets_locked"] = True
        dkeys.append(nd)
    if "downstream_keys" in out or dkeys:
        out["downstream_keys"] = dkeys
    return out


def _prepare_data_for_disk(data: dict) -> dict:
    """Before write: encrypt secrets if vault enabled and unlocked."""
    settings = (data.get("settings") or {}) if isinstance(data, dict) else {}
    if not bool(settings.get("encrypt_keys_at_rest")):
        if any(v.get('checkin_accounts') for v in data.get('vendors', []) if isinstance(v, dict)):
            raise RuntimeError('check-in login accounts require secrets encryption')
        return data
    master = _master_key()
    if not master:
        # refuse to write plaintext while encryption is required
        raise RuntimeError("secrets vault locked — unlock before saving")
    accounts = [a for v in data.get('vendors') or [] if isinstance(v, dict)
                for a in v.get('checkin_accounts') or [] if isinstance(a, dict)]
    if accounts:
        from core.crypto_secrets import verify_master_key
        if (any(a.get('_secrets_locked') for a in accounts)
                or not verify_master_key(master, (settings.get('secrets_kdf') or {}).get('verifier', ''))):
            raise RuntimeError('login account vault mismatch — refusing credential loss')
    return _walk_encrypt_secrets(data, master)


def _hydrate_secrets_in_memory(data: dict) -> dict:
    """After read: decrypt secrets if possible; try env auto-unlock."""
    settings = data.get("settings") or {}
    if bool(settings.get("encrypt_keys_at_rest")):
        _try_env_unlock(settings)
    master = _master_key() if bool(settings.get("encrypt_keys_at_rest")) else None
    # even if encryption off, decrypt any leftover ENC1 blobs when unlocked
    if not bool(settings.get("encrypt_keys_at_rest")):
        master = _master_key()
        # only hydrate encrypted fields if we have a key; else leave as-is for migration
        from core.crypto_secrets import is_encrypted_secret
        has_enc = False
        for v in data.get("vendors") or []:
            for k in (v or {}).get("keys") or []:
                if is_encrypted_secret(str((k or {}).get("api_key") or "")):
                    has_enc = True
                    break
            if has_enc:
                break
            for account in (v or {}).get("checkin_accounts") or []:
                if is_encrypted_secret(str((account or {}).get("password") or "")):
                    has_enc = True
                    break
            if has_enc:
                break
        if not has_enc:
            return data
    return _walk_decrypt_secrets(data, master if bool(settings.get("encrypt_keys_at_rest")) or master else None)


def enable_secrets_encryption(password: str) -> dict:
    """Turn on at-rest encryption: set password, encrypt all secrets, save."""
    global _MASTER_KEY
    from core.crypto_secrets import derive_master_key, generate_salt, make_verifier
    from core.crypto_backup import _b64e

    password = (password or "").strip()
    if len(password) < 6:
        raise ValueError("password must be at least 6 characters")
    with _DATA_LOCK:
        # Load the current SQLite document; legacy JSON is migration-only.
        data = _load_sqlite_document()
        if not isinstance(data, dict):
            data = dict(_DEFAULT_DATA)
        # if already encrypted on disk, unlock first conceptually by reading via hydrate
        settings = data.setdefault("settings", {})
        if settings.get("encrypt_keys_at_rest"):
            # This endpoint enables encryption; it is not a password rotation
            # endpoint. Never decrypt existing ciphertext with a newly derived
            # key (which would silently erase credentials on authentication failure).
            return unlock_secrets(password)
        salt = generate_salt()
        iterations = 200_000
        key = derive_master_key(password, salt, iterations)
        settings["encrypt_keys_at_rest"] = True
        settings["secrets_kdf"] = {
            "salt": _b64e(salt),
            "iterations": iterations,
            "verifier": make_verifier(key),
        }
        with _VAULT_LOCK:
            _MASTER_KEY = key
        # hydrate any existing enc blobs then re-encrypt all
        data = _walk_decrypt_secrets(data, key)
        data = _walk_encrypt_secrets(data, key)
        data["settings"] = settings
        _save_data_core_plain(data)
    return secrets_status()


def disable_secrets_encryption(password: str) -> dict:
    """Turn off encryption: verify password, write plaintext secrets."""
    global _MASTER_KEY
    from core.crypto_secrets import derive_master_key, verify_master_key
    from core.crypto_backup import _b64d

    password = (password or "").strip()
    if not password:
        raise ValueError("password required")
    with _DATA_LOCK:
        data = _load_sqlite_document()
        if any(v.get('checkin_accounts') for v in data.get('vendors', [])):
            raise ValueError('remove check-in login accounts before disabling encryption')
        settings = data.get("settings") or {}
        kdf = settings.get("secrets_kdf") if isinstance(settings.get("secrets_kdf"), dict) else {}
        if not kdf.get("salt"):
            raise ValueError("encryption not configured")
        key = derive_master_key(password, _b64d(str(kdf["salt"])), int(kdf.get("iterations") or 200_000))
        if not verify_master_key(key, str(kdf.get("verifier") or "")):
            raise ValueError("wrong password")
        data = _walk_decrypt_secrets(data, key)
        settings = dict(data.get("settings") or {})
        settings["encrypt_keys_at_rest"] = False
        # keep kdf so user can re-enable with same password optionally — clear for safety
        settings.pop("secrets_kdf", None)
        data["settings"] = settings
        with _VAULT_LOCK:
            _MASTER_KEY = None
        _save_data_core_plain(data)
    return secrets_status()


def is_read_only() -> bool:
    return bool((get_settings() or {}).get("read_only"))


def list_all_tags() -> list[str]:
    """Distinct vendor tags, sorted case-insensitively."""
    seen, out = set(), []
    for v in get_vendors():
        for t in v.get("tags") or []:
            s = str(t or "").strip()
            if not s:
                continue
            k = s.lower()
            if k in seen:
                continue
            seen.add(k)
            out.append(s)
    out.sort(key=lambda x: x.lower())
    return out


def get_models_catalog(endpoint: str = None, modality: str = None, vtype: str = None) -> dict:
    """Aggregate models across all keys for a quick catalog view.

    locations are unique vendors (full vendor name), preferring enabled keys.

    Optional filters:
    - endpoint: fine-grained id (openai_chat, openai_images, …) or comma list
    - modality: chat|image|video|audio|translation
    - vtype: public|relay|key (公益站/中转站/纯KEY)
    """
    from core.endpoints import (
        ALL_ENDPOINTS,
        CHAT_ENDPOINTS,
        catalog_endpoint_options,
        classify_model_endpoints,
        effective_model_endpoints,
        expand_endpoint_values,
        model_is_verified_usable,
        model_modality,
        model_state,
        model_capability_record,
    )
    from core.health_checker import get_all_health_status
    from core.providers import official_vendor_info

    want_endpoints = set(expand_endpoint_values(endpoint)) if endpoint else set()
    want_modality = str(modality or "").strip().lower()
    if want_modality and want_modality not in ("chat", "image", "video", "audio", "translation", "other"):
        want_modality = ""
    want_vtype = str(vtype or "").strip().lower()
    if want_vtype not in ("public", "relay", "key"):
        want_vtype = ""

    health = get_all_health_status()
    by_model: dict[str, dict] = {}
    for v in get_vendors():
        if want_vtype and (v.get("vtype") or "") != want_vtype:
            continue
        vid = v.get("id")
        vname = (v.get("name") or "").strip() or (v.get("provider") or "vendor")
        official = official_vendor_info(v)
        vendor_healthy = any(
            (health.get(f"{vid}:{key.get('id')}") or {}).get("healthy") is True
            for key in v.get("keys") or []
        )
        for k in v.get("keys") or []:
            kid, kname = k.get("id"), k.get("name") or ""
            enabled_key = k.get("enabled") is not False
            disabled = set(k.get("disabled_models") or [])
            ids = list_model_ids(k)
            for mid in ids:
                if not mid:
                    continue
                rec = by_model.setdefault(mid, {
                    "model": mid,
                    "key_count": 0,
                    "vendor_count": 0,
                    "enabled_count": 0,
                    "locations": [],
                    "endpoints": set(),
                    "classified_endpoints": set(),
                    "modalities": set(),
                    "_vendors": set(),
                    "_loc_by_vendor": {},
                    "capabilities": model_capability_record(v, k, mid),
                    "capability_sources": [],
                })
                rec["key_count"] += 1
                rec["_vendors"].add(vid)
                verified = model_is_verified_usable(k, mid)
                model_on = enabled_key and mid not in disabled and verified
                capability = model_capability_record(v, k, mid)
                rec["capability_sources"].append({
                    "vendor_id": vid,
                    "key_id": kid,
                    "capabilities": capability,
                })
                if model_on:
                    rec["enabled_count"] += 1
                # Probed / effective endpoints
                eps = effective_model_endpoints(v, k, mid) if verified else []
                if not eps:
                    st = model_state(k, mid)
                    eps = expand_endpoint_values(
                        st.get("detected") or st.get("selected") or st.get("classified") or []
                    )
                # Always classify so catalog filters work before live probes
                classified = classify_model_endpoints(v, mid)
                st = model_state(k, mid)
                stored_class = expand_endpoint_values(st.get("classified") or [])
                if stored_class:
                    classified = list(dict.fromkeys(list(stored_class) + list(classified)))
                display_eps = list(eps) if eps else list(classified)
                for ep in display_eps:
                    if ep in ALL_ENDPOINTS:
                        rec["endpoints"].add(ep)
                for ep in classified:
                    if ep in ALL_ENDPOINTS:
                        rec["classified_endpoints"].add(ep)
                mod = model_modality(mid)
                rec["modalities"].add(mod)
                # one location entry per vendor; prefer enabled key as jump target
                prev = rec["_loc_by_vendor"].get(vid)
                if not prev or (model_on and not prev.get("active")):
                    rec["_loc_by_vendor"][vid] = {
                        "vendor_id": vid,
                        "vendor_name": vname,
                        "vtype": v.get("vtype") or "",
                        "key_id": kid,
                        "key_name": kname,
                        "key_enabled": enabled_key,
                        "model_enabled": bool(model_on),
                        "model_syncable": bool(model_on),
                        "vendor_healthy": vendor_healthy,
                        "verified": verified,
                        "active": vendor_healthy,
                        "endpoints": list(display_eps),
                        "classified_endpoints": list(classified),
                        **official,
                        "key_count": 1,
                        "capabilities": capability,
                    }
                else:
                    prev["key_count"] = int(prev.get("key_count") or 1) + 1
                    if model_on:
                        prev["active"] = True
                        prev["key_enabled"] = True
                        prev["model_enabled"] = True
                    merged = list(prev.get("endpoints") or [])
                    for ep in display_eps:
                        if ep not in merged:
                            merged.append(ep)
                    prev["endpoints"] = merged
                    cmerged = list(prev.get("classified_endpoints") or [])
                    for ep in classified:
                        if ep not in cmerged:
                            cmerged.append(ep)
                    prev["classified_endpoints"] = cmerged
                    if model_on and not prev.get("model_enabled"):
                        prev["capabilities"] = capability
    items = []
    chat_set = set(CHAT_ENDPOINTS)
    for mid, rec in by_model.items():
        loc_map = rec.pop("_loc_by_vendor", {}) or {}
        # active (normal/enabled) vendors first, then full name
        locations = list(loc_map.values())
        locations.sort(key=lambda x: (0 if x.get("active") else 1, str(x.get("vendor_name") or "").lower()))
        rec["locations"] = locations
        rec["vendor_count"] = len(rec.pop("_vendors", set()))
        endpoints = sorted(rec.pop("endpoints", set()) or [])
        classified_endpoints = sorted(rec.pop("classified_endpoints", set()) or [])
        modalities = sorted(rec.pop("modalities", set()) or [])
        # Heuristic modality always present even before probe
        if not modalities:
            modalities = [model_modality(mid)]
        # Guarantee display endpoints for filter/UI
        if not endpoints:
            endpoints = list(classified_endpoints) or classify_model_endpoints({}, mid)
        rec["endpoints"] = endpoints
        rec["classified_endpoints"] = classified_endpoints or list(endpoints)
        rec["modalities"] = modalities
        rec["modality"] = modalities[0] if len(modalities) == 1 else (model_modality(mid))
        sources = rec.pop("capability_sources", [])
        rec["capability_sources"] = sources
        if want_endpoints:
            have = set(endpoints) | set(classified_endpoints)
            # Chat family: any chat protocol matches any chat filter tag
            if want_endpoints & chat_set and (have & chat_set or rec.get("modality") == "chat"):
                pass
            elif not (have & want_endpoints):
                continue
        if want_modality and want_modality not in modalities and rec.get("modality") != want_modality:
            continue
        # Per-model price (USD per 1M tokens); min=input, max=output
        try:
            from core.pricing import get_model_price
            rec["price"] = get_model_price(mid)
        except Exception:
            rec["price"] = None
        items.append(rec)
    items.sort(key=lambda r: (-r["key_count"], str(r["model"]).lower()))
    return {
        "count": len(items),
        "models": items,
        "endpoint_options": catalog_endpoint_options(),
        "filters": {
            "endpoint": list(want_endpoints) if want_endpoints else [],
            "modality": want_modality or "",
        },
    }


def classify_all_model_endpoints(*, persist: bool = True) -> dict:
    """Classify every inventoried model into endpoint tags.

    Writes ``classified`` on each model's endpoint_capabilities without
    overwriting live ``detected`` / probe results.  Safe to re-run.
    """
    from core.endpoints import classify_model_endpoints, model_modality

    data = _load_data()
    total = 0
    updated = 0
    by_modality: dict[str, int] = {}
    by_endpoint: dict[str, int] = {}
    for vendor in data.get("vendors") or []:
        for key in vendor.get("keys") or []:
            caps = key.setdefault("endpoint_capabilities", {})
            if not isinstance(caps, dict):
                caps = {}
                key["endpoint_capabilities"] = caps
            for mid in list_model_ids(key):
                if not mid:
                    continue
                total += 1
                classified = classify_model_endpoints(vendor, mid)
                mod = model_modality(mid)
                by_modality[mod] = by_modality.get(mod, 0) + 1
                for ep in classified:
                    by_endpoint[ep] = by_endpoint.get(ep, 0) + 1
                prev = caps.get(mid) if isinstance(caps.get(mid), dict) else {}
                state = dict(prev) if prev else {
                    "mode": "auto",
                    "detected": [],
                    "selected": [],
                    "checks": {},
                    "checked_at": "",
                }
                old = list(state.get("classified") or [])
                if old != list(classified):
                    updated += 1
                state["classified"] = list(classified)
                state["modality"] = mod
                state.setdefault("mode", "auto")
                state.setdefault("detected", [])
                state.setdefault("selected", [])
                state.setdefault("checks", {})
                caps[mid] = state
    if persist:
        _save_data(data)
    return {
        "total": total,
        "updated": updated,
        "by_modality": by_modality,
        "by_endpoint": by_endpoint,
        "persisted": bool(persist),
    }


def validate_settings(values):
    import math
    flags = {'health_check_enabled', 'health_auto_disable', 'onboarding_done', 'read_only',
             'health_auto_failover', 'encrypt_keys_at_rest', 'notify_enabled'}
    integers = {'check_interval_seconds', 'health_network_retries', 'health_fail_streak', 'health_ok_streak',
                'health_fail_interval_seconds', 'health_ok_interval_seconds', 'health_archive_streak_days',
                'budget_daily_tokens', 'budget_monthly_tokens', 'notify_min_interval_minutes'}
    for key, value in values.items():
        if key not in _SETTINGS_KEYS:
            raise ValueError('Unknown setting')
        if key in flags:
            valid = type(value) is bool
        elif key in integers:
            valid = type(value) is int
        elif key in ('budget_daily_cost', 'budget_monthly_cost'):
            valid = type(value) in (int, float) and abs(value) < 1e308 and math.isfinite(value)
        elif key == 'notify_events':
            valid = isinstance(value, list) and all(isinstance(item, str) for item in value)
        elif key in ('pricing', 'secrets_kdf', 'gateway', 'last_push', 'data_recovery'):
            valid = isinstance(value, dict)
        else:
            valid = isinstance(value, str)
        if not valid:
            raise ValueError('Invalid type for ' + key)


@_serialized_edit
def update_settings(**kwargs) -> dict:
    validate_settings(kwargs)
    data = _load_data()
    data.setdefault('settings', {}).update(kwargs)
    _save_data(data)
    return data["settings"]


def get_backend_config(backend_name: str) -> dict:
    return _load_data().get("backends", {}).get(backend_name, {})


def get_backend_configs() -> dict:
    return _load_data().get("backends", {})


@_serialized_edit
def save_backend_config(backend_name: str, config: dict) -> None:
    data = _load_data()
    data.setdefault("backends", {})
    data["backends"][backend_name] = config
    _save_data(data)


# ── Usage Statistics ────────────────────────


def add_usage_record(record: dict) -> dict:
    if "success" not in record:
        record["success"] = True
    if "status_code" not in record:
        record["status_code"] = 200 if record.get("success", True) else 500
    _append_usage_records([record])
    return record


def _append_usage_records(new_records: list[dict], *, deduplicate: bool = False) -> tuple[int, int]:
    """Append without replacing records written while an import was scanning."""
    with _USAGE_LOCK:
        _load_usage_raw()  # migrate legacy storage before editing the canonical row
        with edit_kv_payload("usage", {"format": "ai-switch-usage", "version": 1, "records": []}) as payload:
            records = payload if isinstance(payload, list) else payload.setdefault("records", [])
            seen = {str(r.get("source_id")) for r in records if r.get("source_id")} if deduplicate else set()
            next_id = int(_next_id(records))
            added = 0
            for record in new_records:
                sid = str(record.get("source_id") or "")
                if deduplicate and sid and sid in seen:
                    continue
                record["id"] = str(next_id)
                next_id += 1
                records.append(record)
                added += 1
                if deduplicate and sid:
                    seen.add(sid)
            return added, len(records)


_FAKE_SAMPLE_MODELS = {
    "gpt-4o", "gpt-4o-mini", "gpt-4-turbo",
    "deepseek-chat", "deepseek-reasoner",
    "claude-3-opus", "claude-3-sonnet", "claude-3-haiku", "claude-3.5-sonnet",
    "gemini-1.5-pro", "gemini-1.5-flash",
}


def _all_key_models() -> set:
    models = set()
    for v in get_vendors():
        for k in v.get("keys", []):
            models.update(list_model_ids(k))
    return models


def _purge_stale_sample_usage() -> None:
    """Drop demo/sample usage. Detects old synthetic seed (same µs stamp + fake models)."""
    records = _load_usage_raw()
    if not records:
        return

    kept = [r for r in records if not r.get("_sample") and not r.get("_synthetic")]
    if not kept:
        if len(kept) != len(records):
            _save_usage_raw([])
            log.info("Purged %d sample usage records", len(records))
        return

    fracs = {str(r.get("timestamp") or "").split(".")[-1] for r in kept}
    usage_models = {str(r.get("model") or "") for r in kept}
    usage_models.discard("")
    key_models = _all_key_models()
    all_fake_models = bool(usage_models) and usage_models.issubset(_FAKE_SAMPLE_MODELS)
    # Seed generator used identical fractional seconds ".630931" on every row
    synthetic_stamp = len(fracs) == 1 and next(iter(fracs)) == "630931"
    no_real_model = not key_models or not (usage_models & key_models)
    # Drop entire batch when it is clearly the old demo seed
    if synthetic_stamp and all_fake_models and no_real_model:
        removed = len(kept)
        real = [r for r in records if r.get("source") == "openclaw" or r.get("source") == "proxy"]
        _save_usage_raw(real)
        log.info("Purged %d synthetic demo usage records", removed)
        return

    if len(kept) == len(records):
        return
    removed = len(records) - len(kept)
    _save_usage_raw(kept)
    log.info("Purged %d sample/stale usage records", removed)


def _normalize_model_name(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return ""
    # Drop common provider prefixes used by some gateways: "openai/gpt-4o" -> "gpt-4o"
    if "/" in s and not s.startswith("http"):
        left, right = s.split("/", 1)
        if right and left and not left.startswith("models"):
            if _is_provider_prefix(left):
                s = right
    return s


def _is_provider_prefix(left: str) -> bool:
    low = left.lower()
    if low in (
        "openai", "anthropic", "google", "gemini", "deepseek", "openrouter",
        "xai", "groq", "mistral", "cohere", "moonshot", "qwen", "alibaba",
        "volcengine", "doubao", "claude", "meta", "meta-llama", "google-vertex",
        "azure", "bedrock", "vertex", "z-ai", "deepseek-ai", "qwen", "meta-llama",
    ):
        return True
    # org/model style: short slug without spaces
    if low.endswith("-ai") or low.endswith("-org"):
        return True
    return False


def _norm_ts_for_compare(ts: str) -> str:
    """Normalize timestamps so Z / +00:00 / local naive compare consistently (lexicographic ISO)."""
    s = (ts or "").strip()
    if not s:
        return s
    s = s.replace("Z", "+00:00")
    # Drop timezone for string compare after converting offset-aware to comparable local-naive form
    try:
        from datetime import datetime
        if "T" in s:
            # Try parse common forms
            for fmt in (None,):
                try:
                    if s.endswith("+00:00") or (len(s) > 19 and s[19] in "+-"):
                        dt = datetime.fromisoformat(s)
                        # store as UTC naive ISO for ordering
                        if dt.tzinfo is not None:
                            from datetime import timezone
                            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
                        return dt.isoformat(timespec="seconds")
                    return s[:19]
                except Exception:
                    pass
    except Exception:
        pass
    return s[:19] if len(s) >= 19 else s


def get_usage_records(from_ts: str = "", to_ts: str = "",
                      vendor_id: str = "", key_id: str = "",
                      provider: str = "", model: str = "",
                      source: str = "", auto_import: bool = True,
                      estimate_cost: bool = True) -> list[dict]:
    _purge_stale_sample_usage()
    if auto_import:
        try:
            from core.usage_import import import_all_usage
            # Throttle: import at most once per minute unless empty
            data0 = _load_data()
            last = (data0.get("settings") or {}).get("usage_imported_at", "")
            need = not _load_usage_raw()
            if last:
                try:
                    from datetime import datetime, timezone
                    prev = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
                    if prev.tzinfo is None:
                        prev = prev.replace(tzinfo=timezone.utc)
                    age = (datetime.now(timezone.utc) - prev).total_seconds()
                    need = need or age > 60
                except Exception:
                    need = True
            else:
                need = True
            if need:
                import_all_usage()
        except Exception as e:
            log.warning("Usage import skipped: %s", e)

    records = _load_usage_raw()
    from_n = _norm_ts_for_compare(from_ts) if from_ts else ""
    to_n = _norm_ts_for_compare(to_ts) if to_ts else ""
    filtered = []
    for r in records:
        if r.get("_sample") or r.get("_synthetic"):
            continue
        rts = _norm_ts_for_compare(str(r.get("timestamp", "") or ""))
        if from_n and rts and rts < from_n:
            continue
        if to_n and rts and rts > to_n:
            continue
        if vendor_id and str(r.get("vendor_id", "")) != str(vendor_id):
            continue
        if key_id and str(r.get("key_id", "")) != str(key_id):
            continue
        if provider and r.get("provider", "") != provider:
            continue
        if source:
            rs = str(r.get("source") or "unknown")
            if rs != str(source):
                continue
        if model:
            want = _normalize_model_name(str(model)) or str(model)
            raw = str(r.get("model", "") or "")
            got = _normalize_model_name(raw) or raw
            if got != want and raw != str(model):
                if not (raw.endswith("/" + want) or want.endswith("/" + raw) or raw == want):
                    continue
        filtered.append(r)
    filtered.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
    # Fill missing/zero cost with token-based estimate (display + aggregation)
    if estimate_cost:
        try:
            from core.pricing import fill_missing_costs
            fill_missing_costs(filtered)
        except Exception:
            pass
    return filtered


def get_usage_summary(from_ts: str = "", to_ts: str = "",
                      group_by: str = "vendor",
                      vendor_id: str = "", key_id: str = "",
                      provider: str = "", model: str = "",
                      source: str = "", records: Optional[list] = None) -> list[dict]:
    """Summarize usage grouped by vendor, key, provider, model, or source (backend engine)."""
    if records is None:
        records = get_usage_records(
            from_ts, to_ts, vendor_id=vendor_id, key_id=key_id,
            provider=provider, model=model, source=source, auto_import=False,
        )
    key_models = _all_key_models() if group_by == "model" else set()
    groups = {}
    for r in records:
        if group_by == "vendor":
            gkey = str(r.get("vendor_id", r.get("vendor_name", "unknown")))
            name = r.get("vendor_name", gkey) or gkey
        elif group_by == "key":
            gkey = str(r.get("key_id", r.get("key_name", "unknown")))
            name = r.get("key_name", gkey) or gkey
        elif group_by == "provider":
            gkey = r.get("provider", "unknown") or "unknown"
            name = gkey
        elif group_by == "model":
            raw = r.get("model", "") or "unknown"
            gkey = _normalize_model_name(raw) or raw or "unknown"
            name = gkey
        elif group_by == "source":
            gkey = str(r.get("source") or "unknown")
            name = {
                "openclaw": "OpenClaw",
                "opencode": "OpenCode",
                "proxy": "Proxy",
                "claude_code": "Claude Code",
                "codex_cli": "Codex CLI",
                "unknown": "Unknown",
            }.get(gkey) or gkey.replace("_", " ").title()
        else:
            gkey = str(r.get("vendor_id", "unknown"))
            name = r.get("vendor_name", gkey)
        if gkey not in groups:
            groups[gkey] = {
                "id": gkey,
                "name": name,
                "vendor_id": r.get("vendor_id", ""),
                "vendor_name": r.get("vendor_name", ""),
                "key_id": r.get("key_id", "") if group_by == "key" else "",
                "key_name": r.get("key_name", "") if group_by == "key" else "",
                "model": gkey if group_by == "model" else "",
                "provider": r.get("provider", ""),
                "source": gkey if group_by == "source" else (r.get("source") or ""),
                "total_tokens": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cached_input_tokens": 0,
                "cache_write_input_tokens": 0,
                "cost_estimated": False,
                "cost_has_unpriced_cache": False,
                "cost_estimated_count": 0,
                "cost_reported_count": 0,
                "unpriced_cache_tokens": 0,
                "total_cost": 0.0,
                "count": 0,
                "success_count": 0,
                "fail_count": 0,
            }
        g = groups[gkey]
        g["total_tokens"] += r.get("total_tokens", 0) or 0
        g["prompt_tokens"] += r.get("prompt_tokens", 0) or 0
        g["completion_tokens"] += r.get("completion_tokens", 0) or 0
        if r.get("source") == "codex_cli":
            g["cached_input_tokens"] += r.get("cached_input_tokens") or 0
            g["cache_write_input_tokens"] += r.get("cache_write_input_tokens") or 0
            g["cost_has_unpriced_cache"] = bool(g["cached_input_tokens"] or g["cache_write_input_tokens"])
        g["cost_estimated"] |= bool(r.get("_cost_estimated"))
        g["cost_estimated_count"] += int(bool(r.get("_cost_estimated")))
        g["cost_reported_count"] += int(bool(r.get("_cost_reported")))
        if r.get("source") == "codex_cli":
            g["unpriced_cache_tokens"] += (r.get("cached_input_tokens") or 0) + (r.get("cache_write_input_tokens") or 0)
        g["total_cost"] += r.get("cost", 0) or 0
        g["count"] += 1
        ok = r.get("success", True)
        if ok:
            g["success_count"] += 1
        else:
            g["fail_count"] += 1
    result = []
    for g in groups.values():
        g["total_cost"] = round(g["total_cost"], 6)
        g["success_rate"] = round(g["success_count"] / g["count"] * 100, 1) if g["count"] else 0
        result.append(g)

    # When grouping by model, only show models that appear in usage (already true).
    # Prefer matching inventory names so used models are recognizable.
    if group_by == "model" and key_models:
        inv_lower = {m.lower(): m for m in key_models}
        for g in result:
            mid = str(g.get("name") or g.get("id") or "")
            if mid in key_models:
                continue
            # exact case-insensitive
            if mid.lower() in inv_lower:
                canon = inv_lower[mid.lower()]
                g["id"] = canon
                g["name"] = canon
                g["model"] = canon
                continue
            # suffix match: usage "xxx/gpt-4o" vs inventory "gpt-4o"
            for inv in key_models:
                if mid.endswith("/" + inv) or inv.endswith("/" + mid) or mid.endswith(inv) and len(inv) > 4:
                    g["id"] = inv
                    g["name"] = inv
                    g["model"] = inv
                    break
        # merge buckets that collapsed to same model id after canonicalization
        merged = {}
        for g in result:
            mid = g["id"]
            if mid not in merged:
                merged[mid] = g
            else:
                m = merged[mid]
                m["total_tokens"] += g["total_tokens"]
                m["prompt_tokens"] += g["prompt_tokens"]
                m["completion_tokens"] += g["completion_tokens"]
                m["cached_input_tokens"] += g["cached_input_tokens"]
                m["cache_write_input_tokens"] += g["cache_write_input_tokens"]
                m["cost_estimated"] |= g["cost_estimated"]
                m["cost_has_unpriced_cache"] |= g["cost_has_unpriced_cache"]
                m["cost_estimated_count"] += g["cost_estimated_count"]
                m["cost_reported_count"] += g["cost_reported_count"]
                m["unpriced_cache_tokens"] += g["unpriced_cache_tokens"]
                m["total_cost"] = round(m["total_cost"] + g["total_cost"], 6)
                m["count"] += g["count"]
                m["success_count"] += g["success_count"]
                m["fail_count"] += g["fail_count"]
                m["success_rate"] = round(m["success_count"] / m["count"] * 100, 1) if m["count"] else 0
        result = list(merged.values())

    return sorted(result, key=lambda x: x["count"], reverse=True)


def export_backup(*, password: str = "") -> dict:
    """Full system backup payload (vendors + settings + backends).

    If password is non-empty, wrap with optional encryption (stdlib crypto).
    """
    from datetime import datetime, timezone
    from core.quality_regression import strip_workspace_state
    import copy
    data = copy.deepcopy(_load_data())
    strip_workspace_state(data)
    # Preserve established API-key export behavior, but login passwords must
    # always retain their at-rest ciphertext, even inside an outer envelope.
    if secrets_encryption_enabled():
        raw = _load_sqlite_document()
        passwords = {(str(v.get('id')), str(a.get('id'))): a.get('password', '')
                     for v in raw.get('vendors') or [] for a in v.get('checkin_accounts') or []}
        for vendor in data.get('vendors') or []:
            for account in vendor.get('checkin_accounts') or []:
                account['password'] = passwords.get((str(vendor.get('id')), str(account.get('id'))), '')
                account.pop('_secrets_locked', None)
    try:
        from core.accounts import export_accounts
        oauth_accounts = export_accounts()
    except Exception:
        oauth_accounts = []
    payload = {
        "format": "ai-switch-backup",
        "version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "data": {
            "vendors": data.get("vendors") or [],
            "settings": data.get("settings") or {},
            "backends": data.get("backends") or {},
            "accounts": oauth_accounts,
        },
    }
    try:
        from core.gateway import export_config
        payload["data"]["gateway"] = export_config()
    except Exception:
        log.exception("failed to export gateway configuration")
    pwd = (password or "").strip()
    if pwd:
        from core.crypto_backup import encrypt_payload
        return encrypt_payload(payload, pwd)
    return payload


def import_backup(payload: dict, *, mode: str = "merge", password: str = "") -> dict:
    """Import backup. mode=merge|replace.

    merge: upsert vendors by provider/name, skip duplicate secrets
    replace: overwrite vendors/settings/backends entirely
    password: required when payload is encrypted

    Also accepts MetaAPI backups (accounts.sites + accounts.accounts).
    """
    if not isinstance(payload, dict):
        raise ValueError("invalid backup")
    from core.crypto_backup import is_encrypted_backup, maybe_decrypt
    if is_encrypted_backup(payload):
        payload = maybe_decrypt(payload, (password or "").strip() or None)
    # MetaAPI / metapi backup format
    try:
        from core.metapi_import import is_metapi_backup, import_metapi_backup
        if is_metapi_backup(payload):
            return import_metapi_backup(payload, include_disabled=True)
    except ImportError:
        pass
    body = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(body, dict):
        raise ValueError("invalid backup data")
    vendors_in = body.get("vendors")
    if vendors_in is not None and not isinstance(vendors_in, list):
        raise ValueError("vendors must be a list")

    # Preflight supplier-login imports before creating any vendors or keys.
    # Field-level ciphertext is tied to its vault, not to the outer backup
    # password. Reject foreign vaults instead of accepting unreadable passwords.
    import copy
    from core.crypto_secrets import decrypt_if_needed, is_encrypted_secret
    from core.quality_regression import rotate_route, strip_workspace_state
    body = copy.deepcopy(body)
    strip_workspace_state(body)
    vendors_in = body.get("vendors")
    login_rows = [a for v in vendors_in or [] if isinstance(v, dict)
                  for a in v.get("checkin_accounts") or [] if isinstance(a, dict)]
    if login_rows:
        if not secrets_encryption_enabled() or not secrets_unlocked():
            raise ValueError("checkin account import requires unlocked secrets vault")
        local_settings = get_settings()
        source_settings = body.get('settings') or {}
        if (any(is_encrypted_secret(str(a.get('password') or '')) for a in login_rows)
                and source_settings.get('secrets_kdf') != local_settings.get('secrets_kdf')):
            raise ValueError("checkin account import requires matching secrets vault")
        if (isinstance(body.get('settings'), dict)
                and (body['settings'].get('encrypt_keys_at_rest') is False
                     or body['settings'].get('secrets_kdf', local_settings.get('secrets_kdf'))
                     != local_settings.get('secrets_kdf'))):
            raise ValueError("checkin account import cannot replace secrets vault")
        for account in login_rows:
            account['password'] = decrypt_if_needed(str(account.get('password') or ''), _master_key())
        for source_vendor in vendors_in or []:
            if isinstance(source_vendor, dict) and source_vendor.get('checkin_accounts'):
                trial = dict(source_vendor, checkin_accounts=[])
                _merge_import_checkin_accounts(trial, source_vendor['checkin_accounts'])

    mode = (mode or "merge").lower()
    if mode not in ("merge", "replace"):
        mode = "merge"

    data = _load_data()
    added_v = added_k = skipped_k = 0

    if mode == "replace":
        with _DATA_LOCK:
            data = _load_data()
            if vendors_in is not None:
                for vendor in vendors_in:
                    if isinstance(vendor, dict):
                        rotate_route(vendor)
                data["vendors"] = vendors_in
            if isinstance(body.get("settings"), dict):
                data["settings"] = body["settings"]
            if isinstance(body.get("backends"), dict):
                data["backends"] = body["backends"]
            for vendor in data.get("vendors") or []:
                if isinstance(vendor, dict) and vendor.get("checkin_accounts"):
                    incoming = list(vendor.get("checkin_accounts") or [])
                    vendor["checkin_accounts"] = []
                    _merge_import_checkin_accounts(vendor, incoming)
            _save_data_core(data)
        if isinstance(body.get("accounts"), list):
            try:
                from core.accounts import import_accounts
                import_accounts(body["accounts"])
            except Exception:
                log.exception("failed to import oauth accounts from backup")
        gateway_result = {}
        if isinstance(body.get("gateway"), dict):
            from core.gateway import import_config
            gateway_result = import_config(body["gateway"], mode="replace", source_vendors=vendors_in or [])
        return {
            "mode": "replace",
            "vendors": len(data.get("vendors") or []),
            "keys": sum(len(v.get("keys") or []) for v in (data.get("vendors") or [])),
            **gateway_result,
        }

    # merge
    for vin in vendors_in or []:
        if not isinstance(vin, dict):
            continue
        provider = (vin.get("provider") or "custom").strip() or "custom"
        name = (vin.get("name") or provider).strip()
        api_url = (vin.get("api_url") or "").rstrip("/")
        existing = find_vendor_for_import(provider, api_url, name)
        if not existing:
            nv = add_vendor(
                name,
                provider,
                api_url,
                vin.get("endpoint_type") or "openai",
                bool(vin.get("thinking_disabled")),
                vin.get("proxy_target") or "",
                tags=vin.get("tags"),
                checkin_url=vin.get("checkin_url") or "",
            )
            existing = nv
            if not nv.get("_existing"):
                added_v += 1
        vid = existing["id"]
        # reload
        existing = get_vendor(vid) or existing
        for kin in vin.get("keys") or []:
            if not isinstance(kin, dict):
                continue
            secret = _norm_secret(kin.get("api_key") or "")
            if not secret:
                continue
            if find_key_anywhere(secret):
                skipped_k += 1
                continue
            kn = (kin.get("name") or suggest_key_name(secret)).strip() or suggest_key_name(secret)
            entry = add_key(vid, kn, secret, notes=str(kin.get("notes") or ""))
            if entry and not entry.get("_existing"):
                added_k += 1
                fields = {}
                for f in ("models", "default_model", "check_model", "disabled_models", "enabled", "role", "notes"):
                    if f in kin:
                        fields[f] = kin[f]
                if fields:
                    update_key_data(vid, entry["id"], **fields)
            else:
                skipped_k += 1

        existing = get_vendor(vid) or existing
        added_accounts, updated_accounts = _merge_import_checkin_accounts(
            existing, vin.get("checkin_accounts") or [])
        if added_accounts or updated_accounts:
            _save_data(_load_data())

    if isinstance(body.get("settings"), dict):
        # shallow merge settings
        cur = data.get("settings") or {}
        cur.update(body["settings"])
        data = _load_data()
        data["settings"] = cur
        _save_data(data)
    if isinstance(body.get("backends"), dict):
        data = _load_data()
        cur_b = data.get("backends") or {}
        cur_b.update(body["backends"])
        data["backends"] = cur_b
        _save_data(data)

    accounts_added = accounts_updated = 0
    if isinstance(body.get("accounts"), list) and body.get("accounts"):
        try:
            from core.accounts import import_accounts
            res = import_accounts(body["accounts"])
            accounts_added = res.get("added", 0)
            accounts_updated = res.get("updated", 0)
        except Exception:
            log.exception("failed to import oauth accounts from backup")

    gateway_result = {}
    if isinstance(body.get("gateway"), dict):
        from core.gateway import import_config
        gateway_result = import_config(body["gateway"], mode="merge", source_vendors=vendors_in or [])

    return {
        "mode": "merge",
        "vendors_added": added_v,
        "keys_added": added_k,
        "keys_skipped": skipped_k,
        "accounts_added": accounts_added,
        "accounts_updated": accounts_updated,
        **gateway_result,
    }


# ── Policy templates (settings presets) ────


_POLICY_FIELD_KEYS = (
    "check_interval_seconds",
    "health_check_enabled",
    "health_auto_disable",
    "health_auto_failover",
    "health_network_retries",
    "health_fail_streak",
    "health_ok_streak",
    "health_fail_interval_seconds",
    "health_ok_interval_seconds",
    "read_only",
    "budget_daily_cost",
    "budget_monthly_cost",
    "budget_daily_tokens",
    "budget_monthly_tokens",
)


def _builtin_policy_templates() -> list[dict]:
    return [
        {
            "id": "safe_manual",
            "name": "Safe Manual",
            "description": "All automation off. Manual health checks only.",
            "builtin": True,
            "settings": {
                "health_check_enabled": False,
                "health_auto_disable": False,
                "health_auto_failover": False,
                "check_interval_seconds": 300,
                "read_only": False,
                "budget_daily_cost": 0,
                "budget_monthly_cost": 0,
                "budget_daily_tokens": 0,
                "budget_monthly_tokens": 0,
            },
        },
        {
            "id": "auto_watch",
            "name": "Auto Watch",
            "description": "Scheduled health checks every 5 min; never auto-disable or failover.",
            "builtin": True,
            "settings": {
                "health_check_enabled": True,
                "health_auto_disable": False,
                "health_auto_failover": False,
                "check_interval_seconds": 300,
                "read_only": False,
            },
        },
        {
            "id": "strict_failover",
            "name": "Strict Failover",
            "description": "Scheduled checks + auto-disable failed keys + promote backups.",
            "builtin": True,
            "settings": {
                "health_check_enabled": True,
                "health_auto_disable": True,
                "health_auto_failover": True,
                "check_interval_seconds": 180,
                "read_only": False,
            },
        },
        {
            "id": "budget_guard",
            "name": "Budget Guard",
            "description": "Daily $5 / monthly $50 cost alerts; scheduled health checks.",
            "builtin": True,
            "settings": {
                "health_check_enabled": True,
                "health_auto_disable": False,
                "health_auto_failover": False,
                "check_interval_seconds": 300,
                "budget_daily_cost": 5,
                "budget_monthly_cost": 50,
                "budget_daily_tokens": 0,
                "budget_monthly_tokens": 0,
                "read_only": False,
            },
        },
        {
            "id": "read_only_share",
            "name": "Read-only Share",
            "description": "Block mutations (view-only). Turn off in Settings when done.",
            "builtin": True,
            "settings": {
                "read_only": True,
                "health_check_enabled": False,
                "health_auto_disable": False,
                "health_auto_failover": False,
            },
        },
    ]


_CUSTOM_POLICIES_LEGACY = DATA_DIR / "policy_templates.json"


def _load_custom_policies() -> list[dict]:
    data = load_kv_payload("policy_templates")
    if data is None and _CUSTOM_POLICIES_LEGACY.exists():
        # one-time migration from the legacy policy_templates.json
        try:
            with open(_CUSTOM_POLICIES_LEGACY, encoding="utf-8") as f:
                data = json.load(f)
            save_kv_payload("policy_templates", data or {"templates": []})
        except Exception:
            data = None
    items = data if isinstance(data, list) else (data or {}).get("templates") or []
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        settings = it.get("settings") if isinstance(it.get("settings"), dict) else {}
        out.append({
            "id": str(it.get("id") or _sanitize_policy_id(name)),
            "name": name[:80],
            "description": str(it.get("description") or "")[:200],
            "builtin": False,
            "settings": {k: settings[k] for k in _POLICY_FIELD_KEYS if k in settings},
        })
    return out


def _save_custom_policies(items: list[dict]) -> None:
    clean = []
    for it in items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        settings = it.get("settings") if isinstance(it.get("settings"), dict) else {}
        clean.append({
            "id": str(it.get("id") or _sanitize_policy_id(name)),
            "name": name[:80],
            "description": str(it.get("description") or "")[:200],
            "settings": {k: settings[k] for k in _POLICY_FIELD_KEYS if k in settings},
        })
    save_kv_payload("policy_templates", {"templates": clean})


def _sanitize_policy_id(name: str) -> str:
    import re
    s = re.sub(r"[^\w.\-]+", "_", (name or "").strip(), flags=re.UNICODE).strip("._-")[:48]
    return s or "custom"


def list_policy_templates() -> dict:
    """Builtin + custom policy templates."""
    builtins = _builtin_policy_templates()
    custom = _load_custom_policies()
    # avoid id clash: prefix custom if needed
    used = {b["id"] for b in builtins}
    for c in custom:
        if c["id"] in used:
            c["id"] = "custom_" + c["id"]
        used.add(c["id"])
    return {"templates": builtins + custom}


def get_policy_template(template_id: str) -> Optional[dict]:
    tid = (template_id or "").strip()
    for t in list_policy_templates().get("templates") or []:
        if t.get("id") == tid:
            return t
    return None


def apply_policy_template(template_id: str) -> dict:
    """Apply a policy template's settings onto current settings. Returns updated settings."""
    t = get_policy_template(template_id)
    if not t:
        raise ValueError(f"policy not found: {template_id}")
    settings = t.get("settings") or {}
    kwargs = {k: settings[k] for k in _POLICY_FIELD_KEYS if k in settings}
    if not kwargs:
        raise ValueError("policy has no settings")
    return update_settings(**kwargs)


def save_policy_template(name: str, *, description: str = "", settings: Optional[dict] = None) -> dict:
    """Save current (or provided) policy fields as a custom template."""
    name = (name or "").strip()
    if not name:
        raise ValueError("name required")
    cur = get_settings() or {}
    src = settings if isinstance(settings, dict) else cur
    payload_settings = {}
    for k in _POLICY_FIELD_KEYS:
        if k in src:
            payload_settings[k] = src[k]
    if not payload_settings:
        # snapshot from current
        for k in _POLICY_FIELD_KEYS:
            if k in cur:
                payload_settings[k] = cur[k]
    items = _load_custom_policies()
    pid = _sanitize_policy_id(name)
    # replace same name/id
    items = [it for it in items if it.get("id") != pid and (it.get("name") or "").lower() != name.lower()]
    entry = {
        "id": pid,
        "name": name[:80],
        "description": (description or "").strip()[:200],
        "settings": payload_settings,
    }
    items.append(entry)
    _save_custom_policies(items)
    entry["builtin"] = False
    return entry


def delete_policy_template(template_id: str) -> bool:
    tid = (template_id or "").strip()
    if not tid:
        return False
    # never delete builtins
    if any(b["id"] == tid for b in _builtin_policy_templates()):
        raise ValueError("cannot delete builtin policy")
    items = _load_custom_policies()
    new_items = [it for it in items if it.get("id") != tid]
    if len(new_items) == len(items):
        return False
    _save_custom_policies(new_items)
    return True


def find_duplicate_key_groups() -> list[dict]:
    """Group keys by API secret across all vendors. Only groups with count>=2."""
    groups = {}
    for v in get_vendors():
        for k in v.get("keys") or []:
            secret = _norm_secret(k.get("api_key") or "")
            if not secret:
                continue
            groups.setdefault(secret, []).append({
                "vendor_id": v.get("id"),
                "vendor_name": v.get("name"),
                "provider": v.get("provider"),
                "key_id": k.get("id"),
                "key_name": k.get("name"),
                "enabled": k.get("enabled", True),
                "has_models": bool(k.get("models")),
                "preview": (secret[:8] + "…" + secret[-4:]) if len(secret) > 14 else secret[:6] + "…",
            })
    out = []
    for secret, items in groups.items():
        if len(items) < 2:
            continue
        out.append({
            "api_key_preview": items[0]["preview"],
            "count": len(items),
            "keys": items,
            "_secret": secret,  # server-only use; strip before jsonify if needed
        })
    out.sort(key=lambda g: -g["count"])
    return out


def dedupe_keys(*, dry_run: bool = True) -> dict:
    """Keep one key per secret (prefer enabled + has_models + shorter name), remove others.

    Returns summary. When dry_run=True, no writes.
    """
    groups = find_duplicate_key_groups()
    to_remove = []
    kept = []
    for g in groups:
        items = list(g["keys"])
        def score(it):
            s = 0
            if it.get("enabled", True):
                s += 10
            if it.get("has_models"):
                s += 5
            # prefer non "from " names
            n = (it.get("key_name") or "").lower()
            if not n.startswith("from "):
                s += 2
            return s
        items_sorted = sorted(items, key=score, reverse=True)
        keep = items_sorted[0]
        kept.append(keep)
        for it in items_sorted[1:]:
            to_remove.append(it)

    removed = []
    if not dry_run:
        for it in to_remove:
            if delete_key(str(it["vendor_id"]), str(it["key_id"])):
                removed.append(it)
        # also remove empty vendors? optional - skip to be safe
    else:
        removed = to_remove

    return {
        "dry_run": dry_run,
        "groups": len(groups),
        "would_remove" if dry_run else "removed": len(removed),
        "kept": len(kept),
        "items": [
            {
                "vendor_id": it["vendor_id"],
                "vendor_name": it["vendor_name"],
                "key_id": it["key_id"],
                "key_name": it["key_name"],
                "preview": it["preview"],
            }
            for it in removed
        ],
    }


def save_import_snapshot(meta: dict) -> None:
    """Save snapshot of vendors/keys before a bulk import for undo."""
    payload = {
        "meta": meta,
        "backup": export_backup(),
    }
    save_kv_payload("last_import_snapshot", payload)


def load_import_snapshot() -> Optional[dict]:
    try:
        snap = load_kv_payload("last_import_snapshot")
        if snap is None:
            # one-time migration from the legacy last_import_snapshot.json
            path = DATA_DIR / "last_import_snapshot.json"
            if path.exists():
                try:
                    with open(path, encoding="utf-8") as f:
                        snap = json.load(f)
                    save_kv_payload("last_import_snapshot", snap if isinstance(snap, dict) else {})
                except Exception:
                    snap = {}
            else:
                snap = {}
        return snap if isinstance(snap, dict) and snap else None
    except Exception:
        return None


def clear_import_snapshot() -> None:
    try:
        save_kv_payload("last_import_snapshot", {})
    except Exception:
        pass


def undo_last_import() -> dict:
    """Restore vendors from last import snapshot (full data vendors restore merge-safe).

    Strategy: replace vendors/settings/backends from snapshot backup data (vendors only replace
    is safer for undo of batch import). We restore full snapshot data.vendors list.
    """
    snap = load_import_snapshot()
    if not snap or not isinstance(snap.get("backup"), dict):
        raise ValueError("no import snapshot")
    backup = snap["backup"]
    # use replace mode for vendors to fully undo
    result = import_backup(backup, mode="replace")
    clear_import_snapshot()
    return {"restored": True, "snapshot_meta": snap.get("meta") or {}, **result}


def rollback_last_import_snapshot(*, keep_snapshot: bool = True) -> dict:
    """Restore from last import snapshot without clearing it (transaction abort).

    Used when a bulk import fails mid-way so the main data returns to pre-import state.
    keep_snapshot=True leaves undo available; False clears after restore.
    """
    snap = load_import_snapshot()
    if not snap or not isinstance(snap.get("backup"), dict):
        raise ValueError("no import snapshot")
    backup = snap["backup"]
    result = import_backup(backup, mode="replace")
    if not keep_snapshot:
        clear_import_snapshot()
    return {
        "rolled_back": True,
        "snapshot_meta": snap.get("meta") or {},
        **result,
    }


class import_transaction:
    """Context manager: snapshot before bulk import; auto-rollback on exception.

    Usage:
        with import_transaction({"source": "batch.import"}) as tx:
            ... mutate vendors/keys ...
            # on exception: restore snapshot automatically
        # success: snapshot kept for user Undo toast
    """

    def __init__(self, meta: Optional[dict] = None, *, rollback_on_error: bool = True):
        self.meta = meta or {}
        self.rollback_on_error = rollback_on_error
        self._entered = False
        self.rolled_back = False

    def __enter__(self):
        save_import_snapshot(self.meta)
        self._entered = True
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None and self.rollback_on_error and self._entered:
            try:
                rollback_last_import_snapshot(keep_snapshot=False)
                self.rolled_back = True
                log.warning(
                    "import transaction rolled back (%s): %s",
                    (self.meta or {}).get("source") or "import",
                    exc,
                )
            except Exception as e:
                log.error("import transaction rollback failed: %s", e)
        return False


def find_empty_vendors() -> list[dict]:
    """Vendors with zero keys."""
    out = []
    for v in get_vendors():
        if not (v.get("keys") or []):
            out.append({
                "id": v.get("id"),
                "name": v.get("name"),
                "provider": v.get("provider"),
                "api_url": v.get("api_url"),
            })
    return out


def delete_empty_vendors(*, dry_run: bool = True) -> dict:
    empties = find_empty_vendors()
    removed = []
    if not dry_run:
        for e in empties:
            if delete_vendor(str(e["id"])):
                removed.append(e)
    else:
        removed = empties
    return {
        "dry_run": dry_run,
        "count": len(removed),
        "items": removed,
    }


def vendor_url_merge_key(url: str) -> str:
    """Normalize API URL so host + path match with/without trailing /v1."""
    from urllib.parse import urlparse

    u = (url or "").strip()
    if not u:
        return ""
    try:
        p = urlparse(u)
        if not p.scheme or not p.netloc:
            return u.rstrip("/").lower()
        scheme = p.scheme.lower()
        host = p.netloc.lower()
        path = (p.path or "").rstrip("/")
        low = path.lower()
        if low.endswith("/v1"):
            path = path[:-3].rstrip("/")
        return f"{scheme}://{host}{path}".lower()
    except Exception:
        return u.rstrip("/").lower()


def _vendor_keep_score(v: dict) -> tuple:
    keys = v.get("keys") or []
    enabled = sum(1 for k in keys if k.get("enabled") is not False and k.get("api_key"))
    with_models = sum(1 for k in keys if k.get("models"))
    name = (v.get("name") or "").strip()
    name_l = name.lower()
    generic = name_l in (
        "openai", "anthropic", "custom", "gemini", "google", "base", "ase", "api",
    ) or name_l.startswith("https://") or name_l.startswith("http://")
    url = (v.get("api_url") or "").rstrip("/")
    has_v1 = url.lower().endswith("/v1")
    try:
        vid = int(str(v.get("id") or 0))
    except Exception:
        vid = 0
    return (
        len(keys),
        enabled,
        with_models,
        1 if (v.get("checkin_url") or "").strip() else 0,
        0 if generic else 1,
        1 if has_v1 else 0,
        -vid,
    )


def _prefer_api_url(urls: list[str], endpoint_type: str = "openai") -> str:
    cands = [(u or "").strip().rstrip("/") for u in urls if (u or "").strip()]
    if not cands:
        return ""
    ep = (endpoint_type or "openai").lower()
    if ep in ("openai", "openai_chat", "openai_responses", "responses", "codex", ""):
        for u in cands:
            if u.lower().endswith("/v1"):
                return u
    # longest path often more specific
    return max(cands, key=lambda u: (len(u), u))


def _merge_key_into(dst: dict, src: dict) -> None:
    """Enrich destination key with useful fields from source (same secret)."""
    if not (dst.get("models") or []) and (src.get("models") or []):
        dst["models"] = list(src.get("models") or [])
    if not dst.get("default_model") and src.get("default_model"):
        dst["default_model"] = src.get("default_model")
    if not dst.get("check_model") and src.get("check_model"):
        dst["check_model"] = src.get("check_model")
    if src.get("enabled") is True and dst.get("enabled") is False:
        dst["enabled"] = True
    if not (dst.get("notes") or "").strip() and (src.get("notes") or "").strip():
        dst["notes"] = src.get("notes")
    if not dst.get("role") and src.get("role"):
        dst["role"] = src.get("role")
    # merge model health / disabled lists lightly
    if src.get("model_health") and not dst.get("model_health"):
        dst["model_health"] = src.get("model_health")
    src_dis = list(src.get("disabled_models") or [])
    if src_dis:
        cur = list(dst.get("disabled_models") or [])
        for m in src_dis:
            if m not in cur:
                cur.append(m)
        dst["disabled_models"] = cur
    sn = (src.get("name") or "").strip()
    dn = (dst.get("name") or "").strip().lower()
    if sn and (dn.startswith("from ") or dn.startswith("key-") or not dn):
        if not sn.lower().startswith("from "):
            dst["name"] = sn


def _remap_vendor_refs(data: dict, id_map: dict) -> int:
    """Rewrite vendor_id references (downstream routes etc). Returns rewrite count."""
    if not id_map:
        return 0
    n = 0
    for dk in data.get("downstream_keys") or []:
        for r in dk.get("routes") or []:
            old = str(r.get("vendor_id") or "")
            if old in id_map:
                new_id = id_map[old]
                r["vendor_id"] = new_id
                # refresh name if keep vendor present
                keep = next((v for v in data.get("vendors") or [] if str(v.get("id")) == str(new_id)), None)
                if keep:
                    r["vendor_name"] = keep.get("name") or r.get("vendor_name")
                n += 1
    return n


def find_duplicate_vendor_url_groups() -> list[dict]:
    """Group vendors whose api_url matches after /v1 normalization."""
    buckets: dict[str, list] = {}
    for v in get_vendors():
        key = vendor_url_merge_key(v.get("api_url") or "")
        if not key:
            continue
        buckets.setdefault(key, []).append(v)

    groups = []
    for merge_key, items in buckets.items():
        if len(items) < 2:
            continue
        ranked = sorted(items, key=_vendor_keep_score, reverse=True)
        keep = ranked[0]
        merge = ranked[1:]
        groups.append({
            "merge_key": merge_key,
            "count": len(items),
            "keep": {
                "id": keep.get("id"),
                "name": keep.get("name"),
                "provider": keep.get("provider"),
                "api_url": keep.get("api_url"),
                "endpoint_type": keep.get("endpoint_type") or "openai",
                "key_count": len(keep.get("keys") or []),
            },
            "merge": [
                {
                    "id": m.get("id"),
                    "name": m.get("name"),
                    "provider": m.get("provider"),
                    "api_url": m.get("api_url"),
                    "endpoint_type": m.get("endpoint_type") or "openai",
                    "key_count": len(m.get("keys") or []),
                }
                for m in merge
            ],
            "urls": sorted({(x.get("api_url") or "").rstrip("/") for x in items if x.get("api_url")}),
        })
    groups.sort(key=lambda g: -g["count"])
    return groups


@_serialized_edit
def merge_duplicate_vendors_by_url(*, dry_run: bool = True) -> dict:
    """Merge vendors that share the same normalized API URL (with/without /v1).

    - Keep the strongest vendor (most keys / enabled / models / checkin)
    - Move unique secrets into keep; same secret enriches keep key
    - Prefer canonical api_url with /v1 for OpenAI-compatible endpoints
    - Remap downstream route vendor_id to keep id
    - Delete merged vendors
    """
    groups = find_duplicate_vendor_url_groups()
    preview = []
    total_merge_vendors = 0
    total_move_keys = 0
    total_skip_dup_keys = 0

    if dry_run:
        for g in groups:
            move = sum(m["key_count"] for m in g["merge"])
            total_merge_vendors += len(g["merge"])
            total_move_keys += move
            preview.append({
                "merge_key": g["merge_key"],
                "keep": g["keep"],
                "merge": g["merge"],
                "urls": g["urls"],
                "keys_from_merged": move,
            })
        return {
            "dry_run": True,
            "groups": len(groups),
            "would_merge_vendors": total_merge_vendors,
            "would_touch_keys": total_move_keys,
            "items": preview,
        }

    data = _load_data()
    vendors = data.setdefault("vendors", [])
    by_id = {str(v.get("id")): v for v in vendors}
    # API URL equivalence does not prove identical website login origins or
    # identities. Refuse before mutating anything rather than lose accounts
    # when a supplier is deleted, or guess how its credentials should merge.
    for group in groups:
        ids = [group['keep']['id']] + [item['id'] for item in group['merge']]
        if any(by_id.get(str(vid), {}).get('checkin_accounts') for vid in ids):
            raise ValueError('remove or migrate login accounts before merging suppliers')
    id_map: dict[str, str] = {}
    removed_ids: set[str] = set()
    merged_groups = 0

    for g in groups:
        keep_id = str(g["keep"]["id"])
        keep = by_id.get(keep_id)
        if not keep:
            continue
        merge_list = []
        for m in g["merge"]:
            mid = str(m["id"])
            mv = by_id.get(mid)
            if mv and mid != keep_id:
                merge_list.append(mv)
        if not merge_list:
            continue

        # unify api_url
        all_urls = [(keep.get("api_url") or "")] + [(m.get("api_url") or "") for m in merge_list]
        keep["api_url"] = _prefer_api_url(all_urls, keep.get("endpoint_type") or "openai")

        # fill missing metadata from merge candidates
        if not (keep.get("checkin_url") or "").strip():
            for m in merge_list:
                cu = (m.get("checkin_url") or "").strip()
                if cu:
                    keep["checkin_url"] = cu
                    break
        tags = list(keep.get("tags") or [])
        tag_seen = {t.lower() for t in tags if isinstance(t, str)}
        for m in merge_list:
            for t in m.get("tags") or []:
                s = str(t or "").strip()
                if s and s.lower() not in tag_seen:
                    tag_seen.add(s.lower())
                    tags.append(s)
            if not (keep.get("proxy_target") or "").strip() and (m.get("proxy_target") or "").strip():
                keep["proxy_target"] = m.get("proxy_target")
        keep["tags"] = tags[:20]

        # better name if keep is generic protocol brand
        _generic_names = ("openai", "anthropic", "custom", "base", "ase", "api", "gemini", "google")
        kn = (keep.get("name") or "").strip().lower()
        if kn in _generic_names or kn.startswith("http"):
            for m in sorted(merge_list, key=_vendor_keep_score, reverse=True):
                mn = (m.get("name") or "").strip()
                ml = mn.lower()
                if mn and ml not in _generic_names and not ml.startswith("http"):
                    keep["name"] = mn
                    if m.get("provider") and (keep.get("provider") or "").lower() in _generic_names:
                        keep["provider"] = m.get("provider")
                    break

        keep.setdefault("keys", [])
        moved = 0
        skipped = 0
        for m in merge_list:
            for k in list(m.get("keys") or []):
                secret = _norm_secret(k.get("api_key") or "")
                if not secret:
                    continue
                existing = find_key_by_secret(keep, secret)
                if existing:
                    _merge_key_into(existing, k)
                    skipped += 1
                    continue
                new_k = dict(k)
                new_k["id"] = _next_id(keep.get("keys") or [])
                keep.setdefault("keys", []).append(new_k)
                moved += 1
            mid = str(m.get("id"))
            id_map[mid] = keep_id
            removed_ids.add(mid)

        total_move_keys += moved
        total_skip_dup_keys += skipped
        total_merge_vendors += len(merge_list)
        merged_groups += 1
        preview.append({
            "merge_key": g["merge_key"],
            "keep": {
                "id": keep.get("id"),
                "name": keep.get("name"),
                "provider": keep.get("provider"),
                "api_url": keep.get("api_url"),
                "key_count": len(keep.get("keys") or []),
            },
            "merged_ids": [str(m.get("id")) for m in merge_list],
            "keys_moved": moved,
            "keys_deduped": skipped,
        })

    if removed_ids:
        data["vendors"] = [v for v in vendors if str(v.get("id")) not in removed_ids]
        refs = _remap_vendor_refs(data, id_map)
        _save_data(data)
    else:
        refs = 0

    return {
        "dry_run": False,
        "groups": merged_groups,
        "merged_vendors": total_merge_vendors,
        "keys_moved": total_move_keys,
        "keys_deduped": total_skip_dup_keys,
        "refs_remapped": refs,
        "items": preview,
    }


@_serialized_edit
def normalize_legacy_vendor_names(*, dry_run: bool = True) -> dict:
    """Rename legacy ``newapi-*`` vendors using smart-import URL naming.

    This intentionally does not merge vendors. Vendors with different URLs
    remain separate; only their display names are normalized. Name collisions
    receive the same ``-2``, ``-3`` suffix convention as batch import.
    """
    import re

    data = _load_data()
    vendors = data.get("vendors") or []
    legacy = [
        v for v in vendors
        if re.match(r"^newapi(?:[-_ ]+.*)?$", str(v.get("name") or "").strip(), re.I)
        and str(v.get("api_url") or "").strip()
    ]
    used = {
        str(v.get("name") or "").strip().lower()
        for v in vendors
        if v not in legacy and str(v.get("name") or "").strip()
    }
    try:
        from core.batch_import import smart_vendor_name_from_url
    except Exception:
        smart_vendor_name_from_url = None

    items = []
    changed = 0
    # Process in a stable order so rerunning the migration keeps names stable.
    legacy.sort(key=lambda v: (vendor_url_merge_key(v.get("api_url") or ""), str(v.get("id") or "")))
    planned_names = {}
    base_counts = {}
    for vendor in legacy:
        base_name = smart_vendor_name_from_url(vendor.get("api_url") or "").strip() if smart_vendor_name_from_url else ""
        if not base_name:
            continue
        base_key = base_name.lower()
        index = base_counts.get(base_key, 0) + 1
        candidate = base_name if index == 1 else f"{base_name}-{index}"
        while candidate.lower() in used:
            index += 1
            candidate = f"{base_name}-{index}"
        base_counts[base_key] = index
        used.add(candidate.lower())
        planned_names[str(vendor.get("id") or "")] = candidate

    for vendor in legacy:
        old_name = str(vendor.get("name") or "").strip()
        new_name = planned_names.get(str(vendor.get("id") or ""))
        if not new_name or new_name.lower() == old_name.lower():
            continue
        item = {
            "id": vendor.get("id"),
            "old_name": old_name,
            "new_name": new_name,
            "api_url": vendor.get("api_url") or "",
            "key_count": len(vendor.get("keys") or []),
        }
        items.append(item)
        if not dry_run:
            vendor["name"] = new_name
        changed += 1

    if not dry_run and changed:
        _save_data(data)
    return {
        "dry_run": dry_run,
        "count": changed,
        "items": items,
    }


# ── Named config profiles ─────────────────

PROFILES_DIR = DATA_DIR / "profiles"
ACTIVE_PROFILE_PATH = DATA_DIR / "active_profile.json"


def _sanitize_profile_name(name: str) -> str:
    import re
    s = (name or "").strip()
    s = re.sub(r"[^\w.\-]+", "_", s, flags=re.UNICODE)
    s = s.strip("._-")[:64]
    return s or "default"


def list_profiles() -> dict:
    """List named profiles under ~/.ai-switch/profiles/."""
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    active = get_active_profile_name()
    items = []
    for p in sorted(PROFILES_DIR.glob("*.json")):
        try:
            with open(p, encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            meta = {}
        name = p.stem
        items.append({
            "name": name,
            "label": meta.get("label") or name,
            "saved_at": meta.get("saved_at"),
            "vendors": len((meta.get("data") or {}).get("vendors") or []),
            "active": name == active,
        })
    return {"active": active, "profiles": items}


def get_active_profile_name() -> str:
    try:
        if ACTIVE_PROFILE_PATH.exists():
            with open(ACTIVE_PROFILE_PATH, encoding="utf-8") as f:
                d = json.load(f)
            return str(d.get("name") or "default")
    except Exception:
        pass
    return "default"


def set_active_profile_name(name: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(ACTIVE_PROFILE_PATH, "w", encoding="utf-8") as f:
        json.dump({"name": _sanitize_profile_name(name)}, f)


def save_profile(name: str, *, label: str = "") -> dict:
    """Snapshot current data.json into a named profile file."""
    from datetime import datetime, timezone
    name = _sanitize_profile_name(name)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    payload = export_backup()
    payload["label"] = (label or name).strip()[:80]
    payload["saved_at"] = datetime.now(timezone.utc).isoformat()
    path = PROFILES_DIR / f"{name}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return {"name": name, "label": payload["label"], "path": str(path), "saved_at": payload["saved_at"]}


def load_profile(name: str, *, mode: str = "replace") -> dict:
    """Load a named profile into current data (replace recommended)."""
    name = _sanitize_profile_name(name)
    path = PROFILES_DIR / f"{name}.json"
    if not path.exists():
        raise FileNotFoundError(f"profile not found: {name}")
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    result = import_backup(payload, mode=mode)
    set_active_profile_name(name)
    return {"name": name, "mode": mode, **result}


def delete_profile(name: str) -> bool:
    name = _sanitize_profile_name(name)
    path = PROFILES_DIR / f"{name}.json"
    if not path.exists():
        return False
    path.unlink()
    if get_active_profile_name() == name:
        set_active_profile_name("default")
    return True


def switch_profile(name: str) -> dict:
    """Save current as previous active (if any file), then load target profile."""
    # Auto-save current workspace into currently active profile name before switch
    current = get_active_profile_name()
    try:
        if current:
            save_profile(current)
    except Exception:
        pass
    return load_profile(name, mode="replace")


def export_profile(name: str = "", *, password: str = "") -> dict:
    """Export a named profile (or current workspace) as shareable backup.

    If password is set, wrap with encrypted envelope (same format as backup).
    """
    from datetime import datetime, timezone
    from core.quality_regression import strip_workspace_state
    name = _sanitize_profile_name(name) if name else ""
    if name:
        path = PROFILES_DIR / f"{name}.json"
        if not path.exists():
            raise FileNotFoundError(f"profile not found: {name}")
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            raise ValueError("invalid profile file")
    else:
        payload = export_backup()
        name = get_active_profile_name() or "workspace"
        payload["label"] = name
        payload["saved_at"] = datetime.now(timezone.utc).isoformat()

    # Normalize to shareable profile envelope
    out = {
        "format": "ai-switch-profile",
        "version": 1,
        "profile_name": name,
        "label": payload.get("label") or name,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "data": payload.get("data") if isinstance(payload.get("data"), dict) else {
            "vendors": payload.get("vendors") or (payload.get("data") or {}).get("vendors") or [],
            "settings": payload.get("settings") or (payload.get("data") or {}).get("settings") or {},
            "backends": payload.get("backends") or (payload.get("data") or {}).get("backends") or {},
        },
    }
    # If original was already a full backup export, prefer its data block
    if payload.get("format") == "ai-switch-backup" and isinstance(payload.get("data"), dict):
        out["data"] = payload["data"]
    elif isinstance(payload.get("data"), dict) and ("vendors" in payload["data"] or "settings" in payload["data"]):
        out["data"] = payload["data"]

    strip_workspace_state(out['data'])
    from core.crypto_secrets import is_encrypted_secret
    for vendor in out.get('data', {}).get('vendors') or []:
        for account in vendor.get('checkin_accounts') or []:
            secret = str(account.get('password') or '')
            if secret and not is_encrypted_secret(secret) and not (password or '').strip():
                raise ValueError('profile password required for login accounts')

    pwd = (password or "").strip()
    if pwd:
        from core.crypto_backup import encrypt_payload
        return encrypt_payload(out, pwd)
    return out


def import_profile_file(
    payload: dict,
    *,
    password: str = "",
    name: str = "",
    activate: bool = False,
    mode: str = "replace",
) -> dict:
    """Import a shared profile file into local profiles store.

    - Decrypt if encrypted
    - Save as named profile under ~/.ai-switch/profiles/
    - Optionally activate (replace current workspace)
    """
    from datetime import datetime, timezone
    from core.crypto_backup import is_encrypted_backup, maybe_decrypt
    from core.quality_regression import strip_workspace_state
    import copy

    if not isinstance(payload, dict):
        raise ValueError("invalid profile payload")
    if is_encrypted_backup(payload):
        payload = maybe_decrypt(payload, (password or "").strip() or None)

    # Accept profile envelope, plain backup, or raw data
    if payload.get("format") in ("ai-switch-profile", "ai-switch-backup") and isinstance(payload.get("data"), dict):
        data_block = payload["data"]
        default_name = str(payload.get("profile_name") or payload.get("label") or "imported")
        label = str(payload.get("label") or default_name)
    elif isinstance(payload.get("data"), dict):
        data_block = payload["data"]
        default_name = str(payload.get("name") or payload.get("label") or "imported")
        label = str(payload.get("label") or default_name)
    elif isinstance(payload.get("vendors"), list) or isinstance(payload.get("settings"), dict):
        data_block = {
            "vendors": payload.get("vendors") or [],
            "settings": payload.get("settings") or {},
            "backends": payload.get("backends") or {},
        }
        default_name = str(payload.get("name") or "imported")
        label = default_name
    else:
        raise ValueError("unrecognized profile format")

    profile_name = _sanitize_profile_name(name or default_name)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    stored = {
        "format": "ai-switch-backup",
        "version": 1,
        "label": (label or profile_name)[:80],
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "imported_at": datetime.now(timezone.utc).isoformat(),
        "data": {
            "vendors": data_block.get("vendors") or [],
            "settings": data_block.get("settings") or {},
            "backends": data_block.get("backends") or {},
        },
    }
    stored["data"] = copy.deepcopy(stored["data"])
    strip_workspace_state(stored["data"])
    path = PROFILES_DIR / f"{profile_name}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(stored, f, ensure_ascii=False, indent=2)

    result = {
        "name": profile_name,
        "label": stored["label"],
        "path": str(path),
        "vendors": len(stored["data"]["vendors"]),
        "activated": False,
    }
    if activate:
        load_result = load_profile(profile_name, mode=mode or "replace")
        result["activated"] = True
        result["load"] = load_result
    return result


# ── Check-in (签到) ──────────────────────────────────────────


def vendor_supports_checkin(vendor: dict) -> bool:
    return bool(((vendor or {}).get("checkin_url") or "").strip())


def list_checkin_vendors(
    *,
    vendor_id: str = "",
    support: str = "all",
    vtype: str = "",
) -> list[dict]:
    """List vendors for check-in page with filters.

    support: all | yes | no
    vtype: public|relay|key (公益站/中转站/纯KEY)
    """
    want_vtype = _normalize_vendor_type(vtype)
    out = []
    for v in get_vendors():
        if vendor_id and str(v.get("id")) != str(vendor_id):
            continue
        if want_vtype and (v.get("vtype") or "") != want_vtype:
            continue
        url = (v.get("checkin_url") or "").strip()
        supports = bool(url)
        if support == "yes" and not supports:
            continue
        if support == "no" and supports:
            continue
        keys = v.get("keys") or []
        enabled_keys = [k for k in keys if k.get("enabled") is not False and k.get("api_key")]
        out.append({
            "id": v.get("id"),
            "name": v.get("name") or "",
            "provider": v.get("provider") or "",
            "api_url": v.get("api_url") or "",
            "checkin_url": url,
            "supports_checkin": supports,
            "key_count": len(keys),
            "enabled_key_count": len(enabled_keys),
            "tags": v.get("tags") or [],
            "vtype": v.get("vtype") or "",
        })
    out.sort(key=lambda x: (0 if x["supports_checkin"] else 1, (x.get("name") or "").lower()))
    return out

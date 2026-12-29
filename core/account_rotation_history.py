"""Local ledger for completed automatic rotations, not attempts or activations.

Only a future trusted executor should call the writer after confirming a real
change. This module grants no permission and neither performs nor reserves a
switch. No tools, provider credentials, or gateway routes are accessed here.
"""
from __future__ import annotations

import math
import re
import sqlite3
import time
from uuid import UUID

from core import data
from core.account_rotation import MAX_COOLDOWN_SECONDS, MAX_HISTORY_ITEMS
from core.accounts import PROVIDERS, _norm_provider


_RETENTION_SECONDS = max(MAX_COOLDOWN_SECONDS, 3600)


class RotationHistoryUnavailable(RuntimeError):
    """Persisted history could not be read safely for a preview."""


def _history_provider(provider: str) -> str:
    normalized = _norm_provider(provider)
    if normalized not in PROVIDERS:
        raise ValueError("unknown account provider for persisted rotation history")
    return normalized


def _local_id(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None


def record_completed_rotation(*, event_id: UUID, provider: str, completed_at: float,
                              from_account_id: str, to_account_id: str) -> bool:
    """Store a server-confirmed change, returning False for an identical retry.

    The executor must supply the same server-generated event ID and completion
    time on retries, and must confirm both local account IDs belong to the same
    provider at execution. Pruning and deduplication cover the retained window;
    delayed writes outside that window are rejected. No runtime caller yet.
    """
    provider = _history_provider(provider)
    if not isinstance(event_id, UUID) or event_id.version != 4:
        raise ValueError("rotation event_id must be a version 4 UUID")
    if not (_local_id(from_account_id) and _local_id(to_account_id)) or from_account_id == to_account_id:
        raise ValueError("rotation requires distinct local account IDs")
    if type(completed_at) not in (int, float) or not 0 <= completed_at <= 10_000_000_000:
        raise ValueError("invalid rotation completion time")

    data._ensure_sqlite()
    entry = (provider, completed_at, from_account_id, to_account_id)
    with data._SQLITE_WRITE_LOCK:
        conn = data._sqlite_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            cutoff = now - _RETENTION_SECONDS
            if not cutoff < completed_at <= now:
                raise ValueError("rotation completion time must be within the retained window")
            conn.execute("DELETE FROM account_rotation_history WHERE completed_at <= ?", (cutoff,))
            previous = conn.execute(
                "SELECT provider, completed_at, from_account_id, to_account_id "
                "FROM account_rotation_history WHERE event_id=?", (event_id.hex,),
            ).fetchone()
            if previous is not None:
                if previous != entry:
                    raise ValueError("rotation event_id already describes a different change")
                conn.commit()
                return False
            conn.execute(
                "INSERT INTO account_rotation_history "
                "(event_id, provider, completed_at, from_account_id, to_account_id) VALUES (?, ?, ?, ?, ?)",
                (event_id.hex, *entry),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def read_rotation_history(provider: str) -> tuple[list[dict], float]:
    """Return a bounded snapshot and evaluation time without initializing storage."""
    provider = _history_provider(provider)
    started = time.time()
    try:
        conn = sqlite3.connect(data.SQLITE_PATH.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.75)
        try:
            data._configure_wal_close(conn)
            rows = conn.execute(
                "SELECT completed_at, from_account_id, to_account_id "
                "FROM account_rotation_history WHERE provider=? AND completed_at>? "
                "LIMIT ?", (provider, started - _RETENTION_SECONDS, MAX_HISTORY_ITEMS + 1),
            ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        raise RotationHistoryUnavailable from None
    now = time.time()
    if len(rows) > MAX_HISTORY_ITEMS or now < started:
        raise RotationHistoryUnavailable
    history = []
    for at, source, target in rows:
        if not isinstance(at, (float, int)) or not math.isfinite(at) or not 0 <= at <= min(now, 10_000_000_000):
            raise RotationHistoryUnavailable
        if not (_local_id(source) and _local_id(target)) or source == target:
            raise RotationHistoryUnavailable
        if at > now - _RETENTION_SECONDS:
            history.append({"provider": provider, "at": at, "from_account_id": source, "to_account_id": target})
    return history, now

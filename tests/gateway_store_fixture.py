"""Transaction adapter for gateway tests that inject an in-memory KV store."""
from contextlib import contextmanager
from threading import RLock


def attach_transactions(monkeypatch, gw):
    lock = RLock()

    @contextmanager
    def edit(key, default):
        with lock:
            rows = gw.load_kv_payload(key, default)
            yield rows
            gw.save_kv_payload(key, rows)

    monkeypatch.setattr(gw, 'edit_kv_payload', edit)

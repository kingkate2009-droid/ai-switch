"""Pytest fixtures/guards shared by the test suite.

Loaded by pytest *before* any test module is imported, which is the only point
at which redirecting ``HOME`` still isolates every data path: ``core.data``,
``core.audit``, ``core.health_checker`` and ``core.health_history`` all resolve
``~/.ai-switch`` at import time.

Without this, running the suite could write to the developer's real AI Switch
database (vendor creation, audit rows, health cache).
"""
from isolation import HOME
import pytest


@pytest.fixture(autouse=True)
def clean_store():
    """Reset SQLite and caches between tests, keeping import-time paths stable."""
    from core import data
    from core import health_checker
    from core import pricing
    assert data.DATA_DIR.is_relative_to(__import__('pathlib').Path(HOME))
    data._ensure_sqlite()
    conn = data._sqlite_connection()
    try:
        conn.execute("DELETE FROM app_state")
        conn.execute("DELETE FROM account_refresh_leases")
        conn.execute("DELETE FROM account_rotation_history")
        conn.execute("DELETE FROM media_jobs")
    finally:
        conn.close()
    data._invalidate_doc_cache()
    pricing.clear_pricing_cache()
    data._save_data({"vendors": [], "settings": {}, "backends": {}})
    health_checker.invalidate_health_cache_snapshot()
    yield
    data._invalidate_doc_cache()
    pricing.clear_pricing_cache()
    health_checker.invalidate_health_cache_snapshot()

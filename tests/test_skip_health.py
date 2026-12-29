"""Per-key opt-out of global health monitoring.

A key can carry ``skip_health_monitoring: true``:

1. It is always syncable — a failed/stale verdict must not keep it out of
   engine configs (that is the "一直可用" promise).
2. It is never probed by scheduled or bulk rounds; the explicit per-key check
   button is still available.
3. It is still subject to the global enable flag and an API key must exist.
4. Health-driven auto-disable/auto-archive never touches it.

Run standalone:  python3 tests/test_skip_health.py
Or with pytest:  pytest tests/test_skip_health.py
"""
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core.endpoints as endpoints                # noqa: E402
import core.health_checker as health              # noqa: E402

VENDOR_ID = "v1"
KEY_ID = "k1"
VENDOR = {"id": VENDOR_ID, "name": "V", "provider": "openai", "api_url": "https://v.example/v1"}
BAD_VERDICT = {"healthy": False, "checked_at": "2026-01-01T00:00:00+00:00"}


def _key(**extra):
    base = {
        "id": KEY_ID,
        "name": "key-k1",
        "api_key": "sk-test",
        "enabled": True,
        "models": ["m1"],
        "skip_health_monitoring": True,
    }
    base.update(extra)
    return base


def _policy(key, verdict=None, monitoring=True, force=False):
    return health.key_sync_policy(
        key, verdict or {}, monitoring=monitoring, force=force, max_age_hours=24,
    )


def test_skipped_key_ignores_failed_verdict():
    assert _policy(_key(), BAD_VERDICT, monitoring=True) is True


def test_skipped_key_ignores_missing_verdict():
    assert _policy(_key(), {}, monitoring=True) is True


def test_skipped_key_still_needs_api_key_and_enabled():
    assert _policy(_key(api_key=""), BAD_VERDICT, monitoring=True) is False
    assert _policy(_key(enabled=False), BAD_VERDICT, monitoring=True) is False


def test_skip_flag_is_opt_in():
    key = _key()
    key.pop("skip_health_monitoring")
    assert _policy(key, BAD_VERDICT, monitoring=True) is False


def test_is_key_backend_syncable_bypasses_cache_lookup():
    # Short-circuits before the cache is even consulted.
    assert health.is_key_backend_syncable(
        VENDOR_ID, _key(), cache={}, max_age_hours=None,
    ) is True


def test_skipped_key_resolves_endpoints_without_health():
    key = _key(model_health={"m1": {"healthy": False, "checked_at": "2026-11-16T00:00:00+00:00"}})
    assert endpoints.effective_model_endpoints(VENDOR, key, "m1") != []


def test_skipped_key_ignores_health_disabled_models():
    from core.data import get_enabled_models
    key = _key(models=["m1", "m2"], disabled_models=["m2"])
    assert get_enabled_models(key) == ["m1", "m2"]
    key["skip_health_monitoring"] = False
    assert get_enabled_models(key) == ["m1"]


def test_skipped_key_resolves_endpoints_for_disabled_model():
    key = _key(models=["m1", "m2"], disabled_models=["m2"])
    assert endpoints.effective_model_endpoints(VENDOR, key, "m2") != []
    key["skip_health_monitoring"] = False
    assert endpoints.effective_model_endpoints(VENDOR, key, "m2") == []


def test_bulk_round_never_probes_skipped_keys():
    vendor = {"id": VENDOR_ID, "name": "V", "keys": [
        _key(),
        _key(id="k2", name="normal", skip_health_monitoring=False),
    ]}
    probed = []

    def _fake_check(vendor_id, key_id, **kwargs):
        probed.append(key_id)
        return {"vendor_id": vendor_id, "key_id": key_id, "healthy": True,
                "latency_ms": 1, "checked_at": "2026-11-16T00:00:00+00:00"}

    # Patch every write/network side effect so the test never touches the real
    # store, cache, engines, or network.
    import backends
    import core.data as data_mod
    import core.downstream as downstream_mod
    import core.providers as providers_mod

    originals = {
        (health, "get_vendors"): health.get_vendors,
        (health, "check_key_health"): health.check_key_health,
        (health, "_load_cache"): health._load_cache,
        (health, "_save_cache"): health._save_cache,
        (health, "update_keys_data_bulk"): health.update_keys_data_bulk,
        (health, "save_kv_payload"): health.save_kv_payload,
        (health, "load_kv_payload"): health.load_kv_payload,
        (backends, "reconcile_all_async"): backends.reconcile_all_async,
        (data_mod, "update_vendor_availability_bulk"): data_mod.update_vendor_availability_bulk,
        (downstream_mod, "rebuild_all_downstream_routes"): downstream_mod.rebuild_all_downstream_routes,
        (providers_mod, "check_vendor_availability"): providers_mod.check_vendor_availability,
    }
    health.get_vendors = lambda: [vendor]
    health.check_key_health = _fake_check
    health._load_cache = lambda: {}
    health._save_cache = lambda cache: None
    health.update_keys_data_bulk = lambda items: 0
    health.save_kv_payload = lambda key, payload: None
    health.load_kv_payload = lambda key: {}
    backends.reconcile_all_async = lambda: None
    data_mod.update_vendor_availability_bulk = lambda *a, **k: None
    downstream_mod.rebuild_all_downstream_routes = lambda: None
    providers_mod.check_vendor_availability = lambda v: {}
    try:
        rows = health.check_all_keys(include_disabled=True, force=True, concurrency=1)
    finally:
        for (mod, attr), value in originals.items():
            setattr(mod, attr, value)

    assert probed == ["k2"]
    skipped = [r for r in rows if r.get("skip_reason") == "health_monitoring_skipped"]
    assert len(skipped) == 1
    assert skipped[0].get("key_id") == "k1"


def main():
    tests = [
        (name, fn) for name, fn in sorted(globals().items())
        if name.startswith("test_") and callable(fn)
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS  {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL  {name}: {exc!r}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

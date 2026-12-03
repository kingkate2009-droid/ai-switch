"""Health-gate policy for sync.

The rules under test:

1. With global health monitoring **on**, only keys with a passing verdict are
   written to engines.
2. A key the user explicitly asked to sync (``force``) skips health verdicts
   entirely -- clicking sync is an instruction, not a request for a probe.
3. With global health monitoring **off** nothing maintains verdicts, so every
   enabled key with an API key stays syncable ("always usable").
4. A forced key still has to exist as enabled with an API key.

These tests exercise ``core.health_checker.key_sync_policy`` (the pure
decision) plus the thread-local force scope, so they do not depend on the
health cache, the settings file, or patches installed by other test modules.

Run standalone:  python3 tests/test_force_sync.py
Or with pytest:  pytest tests/test_force_sync.py
"""
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import backends                                   # noqa: E402
import core.endpoints as endpoints                # noqa: E402
import core.health_checker as health              # noqa: E402
from backends.base import BackendAdapter          # noqa: E402

VENDOR_ID = "v1"
KEY_ID = "k1"
KEY = {
    "id": KEY_ID,
    "name": "key-k1",
    "api_key": "sk-test",
    "enabled": True,
    "models": ["m1"],
    # Model inventory exists, but no probe ever succeeded.
    "model_health": {},
}


def _clear_force_scope():
    for attr in ("force_keys", "force_vendors"):
        if hasattr(backends._tls, attr):
            delattr(backends._tls, attr)


KEY_WITH_DISABLED = {
    "id": KEY_ID,
    "name": "key-k1",
    "api_key": "sk-test",
    "enabled": True,
    "models": [{"id": "m1", "name": "m1"}, {"id": "m2", "name": "m2"}],
    # m2 failed a health check and was parked here by the checker.
    "disabled_models": ["m2"],
    "model_health": {"m2": {"healthy": False, "checked_at": "2020-01-01T00:00:00+00:00"}},
}

VENDOR = {"id": VENDOR_ID, "name": "V", "provider": "openai", "api_url": "https://v.example/v1"}


class _DummyAdapter(BackendAdapter):
    name = "dummy"
    display_name = "Dummy"

    def reconcile(self):  # pragma: no cover - not used by these tests
        return None


def _policy(monitoring, force=False, verdict=None, max_age_hours=24, key=None):
    return health.key_sync_policy(
        dict(key or KEY), verdict or {},
        monitoring=monitoring, force=force, max_age_hours=max_age_hours,
    )


def _fresh_verdict(**extra):
    verdict = {
        "healthy": True,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 60)),
    }
    verdict.update(extra)
    return verdict


# --------------------------------------------------------------------------
# Policy
# --------------------------------------------------------------------------

def test_monitoring_on_requires_a_passing_verdict():
    assert _policy(monitoring=True) is False


def test_key_verdict_alone_is_not_enough():
    # Key-level verdict exists, but no model/endpoint probe does; monitoring
    # cannot declare the key usable on the key verdict alone.
    assert _policy(monitoring=True, verdict=_fresh_verdict(), max_age_hours=None) is False


def test_stale_key_verdict_still_gates_by_default():
    old = _fresh_verdict(checked_at="2020-01-01T00:00:00+00:00")
    assert _policy(monitoring=True, verdict=old) is False


def test_force_skips_health_verdicts():
    assert _policy(monitoring=True) is False
    assert _policy(monitoring=True, force=True) is True


def test_monitoring_off_makes_every_enabled_key_syncable():
    assert _policy(monitoring=False) is True
    # Even a recorded failure is ignored: nothing is maintaining verdicts.
    failed = {"healthy": False, "checked_at": "2020-01-01T00:00:00+00:00"}
    assert _policy(monitoring=False, verdict=failed) is True
    assert _policy(monitoring=False, verdict=failed, max_age_hours=24) is True


def test_disabled_or_keyless_keys_never_sync():
    assert _policy(monitoring=False, key=dict(KEY, enabled=False)) is False
    assert _policy(monitoring=False, key=dict(KEY, api_key="")) is False
    assert _policy(monitoring=True, force=True, key=dict(KEY, enabled=False)) is False
    assert _policy(monitoring=True, force=True, key=dict(KEY, api_key="")) is False


# --------------------------------------------------------------------------
# Forced sync writes every fetched model, not only health-approved ones
# --------------------------------------------------------------------------

def test_plain_sync_respects_health_disabled_models():
    adapter = _DummyAdapter()
    _clear_force_scope()
    assert adapter.models_for_sync(VENDOR, KEY_WITH_DISABLED) == ["m1"]


def test_forced_sync_writes_all_fetched_models():
    adapter = _DummyAdapter()
    _clear_force_scope()
    try:
        backends._tls.force_keys = {f"{VENDOR_ID}:{KEY_ID}"}
        assert adapter.models_for_sync(VENDOR, KEY_WITH_DISABLED) == ["m1", "m2"]
    finally:
        _clear_force_scope()


def test_forced_sync_resolves_endpoints_for_disabled_model():
    _clear_force_scope()
    # Without force the disabled model has no endpoints, so no engine can
    # express it.
    assert endpoints.effective_model_endpoints(VENDOR, KEY_WITH_DISABLED, "m2") == []
    try:
        backends._tls.force_keys = {f"{VENDOR_ID}:{KEY_ID}"}
        assert endpoints.effective_model_endpoints(VENDOR, KEY_WITH_DISABLED, "m2") != []
    finally:
        _clear_force_scope()


# --------------------------------------------------------------------------
# Force scope (what reconcile_all sets from an explicit push)
# --------------------------------------------------------------------------

def test_force_scope_marks_key():
    _clear_force_scope()
    try:
        assert backends.base.is_forced_key(VENDOR_ID, KEY_ID) is False
        backends._tls.force_keys = {f"{VENDOR_ID}:{KEY_ID}"}
        assert backends.base.is_forced_key(VENDOR_ID, KEY_ID) is True
        assert backends.base.is_forced_key(VENDOR_ID, "other") is False
    finally:
        _clear_force_scope()


def test_force_vendor_scope_marks_all_its_keys():
    _clear_force_scope()
    try:
        backends._tls.force_vendors = {VENDOR_ID}
        assert backends.base.is_forced_key(VENDOR_ID, "anything") is True
        assert backends.base.is_forced_key("other-vendor", KEY_ID) is False
    finally:
        _clear_force_scope()


def test_monitoring_off_ignores_failed_model_probe():
    # key_health_ignored() consults the global switch, so effective endpoints
    # fall back to inventory/classifier instead of "explicitly failed".
    endpoints._MONITOR_STATE.update({"at": time.monotonic(), "value": False})
    key = dict(KEY)
    key["model_health"] = {"m1": {"healthy": False, "checked_at": "2020-01-01T00:00:00+00:00"}}
    eps = endpoints.effective_model_endpoints(
        {"id": VENDOR_ID, "name": "V", "provider": "openai"}, key, "m1"
    )
    assert eps, "no endpoint candidates for an inventory model with monitoring off"


TESTS = (
    test_monitoring_on_requires_a_passing_verdict,
    test_key_verdict_alone_is_not_enough,
    test_stale_key_verdict_still_gates_by_default,
    test_force_skips_health_verdicts,
    test_monitoring_off_makes_every_enabled_key_syncable,
    test_disabled_or_keyless_keys_never_sync,
    test_plain_sync_respects_health_disabled_models,
    test_forced_sync_writes_all_fetched_models,
    test_forced_sync_resolves_endpoints_for_disabled_model,
    test_force_scope_marks_key,
    test_force_vendor_scope_marks_all_its_keys,
    test_monitoring_off_ignores_failed_model_probe,
)

if __name__ == "__main__":
    failures = 0
    for fn in TESTS:
        try:
            fn()
            print(f"PASS  {fn.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL  {fn.__name__}\n      {exc}")
    print(f"\n{len(TESTS) - failures}/{len(TESTS)} passed")
    sys.exit(1 if failures else 0)

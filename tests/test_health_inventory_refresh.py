"""Inventory-first checks, with all network and persistence isolated."""
from copy import deepcopy
from unittest.mock import Mock

import pytest

import backends
import core.data as data
import core.downstream as downstream
import core.health_checker as health
import core.providers as providers


@pytest.fixture
def scenario(monkeypatch):
    key = {
        "id": "test-key", "api_key": "fake-test-key", "enabled": True,
        "models": ["removed"], "default_model": "removed",
        "check_model": "removed", "check_models": ["removed"],
        "disabled_models": ["removed"], "sync_models": ["removed"],
        "model_health": {"removed": {"healthy": True}},
        "endpoint_capabilities": {"removed": {}},
    }
    vendor = {"id": "test-vendor", "api_url": "https://example.invalid/v1",
              "provider": "openai", "keys": [key]}
    events = []
    scan = Mock(side_effect=lambda *args: (events.append("scan") or (["new-a", "new-b"], None, True)))

    def probe(vid, kid, mid, **kwargs):
        events.append("probe:" + mid)
        return {"detected": ["openai_chat"], "latency_ms": 1,
                "checks": {"openai_chat": {"healthy": True, "message": "ok"}}}

    def update(vid, kid, **updates):
        data._apply_key_fields(key, deepcopy(updates), vendor)
        return deepcopy(key)

    monkeypatch.setattr(health, "get_vendor", lambda vid: deepcopy(vendor))
    monkeypatch.setattr(health, "get_vendors", lambda: [deepcopy(vendor)])
    monkeypatch.setattr(health, "get_settings", lambda: {})
    monkeypatch.setattr(health, "_network_retry_attempts", lambda: 1)
    monkeypatch.setattr(health, "scan_models_with_status", scan)
    monkeypatch.setattr(health, "check_model_endpoints", probe)
    monkeypatch.setattr(health, "update_key_data", update)
    monkeypatch.setattr(health, "update_keys_data_bulk", Mock())
    monkeypatch.setattr(health, "_load_cache", lambda: {})
    monkeypatch.setattr(health, "_save_cache", Mock())
    monkeypatch.setattr(health, "load_kv_payload", Mock(side_effect=AssertionError("unexpected read")))
    monkeypatch.setattr(health, "save_kv_payload", Mock(side_effect=AssertionError("unexpected write")))
    monkeypatch.setattr(health, "reconcile_all", Mock())
    monkeypatch.setattr(backends, "reconcile_all_async", Mock())
    monkeypatch.setattr(downstream, "rebuild_all_downstream_routes", Mock())
    monkeypatch.setattr(providers, "check_vendor_availability", Mock(return_value={}))
    monkeypatch.setattr(data, "update_vendor_availability_bulk", Mock())
    return vendor, key, events, scan


def test_quick_scheduled_round_refreshes_existing_inventory_and_skips_opt_out(scenario):
    vendor, key, events, scan = scenario
    vendor["keys"].append({**key, "id": "excluded", "skip_health_monitoring": True})
    rows = health.check_all_keys(only_due=True, quick=True)
    assert events == ["scan", "probe:new-a"]
    scan.assert_called_once()
    assert next(r for r in rows if r["key_id"] == "test-key")["models_refreshed"] is True
    assert next(r for r in rows if r["key_id"] == "excluded")["skipped"] is True
    data.update_vendor_availability_bulk.assert_called_once()


def test_check_all_models_refreshes_and_probes_only_new_inventory(scenario):
    vendor, key, events, scan = scenario
    result = health.check_key_models(vendor["id"], key["id"])
    assert events == ["scan", "probe:new-a", "probe:new-b"]
    assert result["models_refreshed"] is True
    assert key["models"] == ["new-a", "new-b"]
    assert "removed" not in key["model_health"]
    assert "removed" not in key["endpoint_capabilities"]
    assert key["disabled_models"] == []
    assert key["sync_models"] == []
    assert key["check_models"] == []
    assert key["check_model"] == ""
    assert key["default_model"] == "new-a"


def test_successful_empty_inventory_does_not_probe_old_models(scenario):
    vendor, key, events, scan = scenario
    scan.side_effect = lambda *args: (events.append("scan") or ([], None, True))
    result = health.check_key_models(vendor["id"], key["id"])
    assert events == ["scan"]
    assert result["models_refreshed"] is True
    assert key["models"] == []
    assert key["default_model"] == ""
    assert key["model_health"] == {}


@pytest.mark.parametrize("raises", [False, True])
def test_scan_failure_preserves_inventory_and_reports_error(scenario, raises):
    vendor, key, events, scan = scenario

    def fail(*args):
        events.append("scan")
        if raises:
            raise RuntimeError("inventory unavailable")
        return [], "inventory unavailable", False

    scan.side_effect = fail
    result = health.check_key_models(vendor["id"], key["id"])
    assert events == ["scan", "probe:removed"]
    assert key["models"] == ["removed"]
    assert result["models_refreshed"] is False
    assert "inventory unavailable" in result["inventory_error"]


@pytest.mark.parametrize("all_models", [False, True])
@pytest.mark.parametrize("inventory", [[], ["manual-a", "manual-b"]])
def test_manual_inventory_never_scans_or_borrows_sibling_models(scenario, all_models, inventory):
    vendor, key, events, scan = scenario
    key.update(fetch_models=False, models=inventory)
    vendor["keys"].append({"id": "sibling", "models": ["sibling-only"]})
    if all_models:
        result = health.check_key_models(vendor["id"], key["id"])
        assert result["inventory_error"] is None
    else:
        result = health.check_key_health(vendor["id"], key["id"], quick=True)
    scan.assert_not_called()
    assert all(event in ["probe:" + mid for mid in inventory] for event in events)
    assert len(events) == (len(inventory) if all_models else min(1, len(inventory)))
    assert result["models_refreshed"] is False


def test_key_aliases_survive_refresh_and_are_independent(scenario):
    from backends.opencode import OpenCodeAdapter
    vendor, key, events, scan = scenario
    data._apply_key_fields(key, {"model_aliases": {"new-a": "First key name"}}, vendor)
    other = {"models": ["new-a"]}
    data._apply_key_fields(other, {"model_aliases": {"new-a": "Second key name"}}, vendor)
    health.check_key_models(vendor["id"], key["id"])
    assert OpenCodeAdapter._models_map(key, include_all=True)["new-a"]["name"] == "First key name"
    assert OpenCodeAdapter._models_map(other)["new-a"]["name"] == "Second key name"
    data._apply_key_fields(key, {"model_aliases": {"new-b": "Another name"}}, vendor)
    data._apply_key_fields(key, {"model_aliases": {"new-a": ""}}, vendor)
    assert OpenCodeAdapter._models_map(key, include_all=True)["new-a"]["name"] == "new-a"
    assert key["model_aliases"]["new-b"] == "Another name"
    assert other["model_aliases"]["new-a"] == "Second key name"


@pytest.mark.parametrize('all_models', [False, True])
def test_refresh_keeps_only_declared_efforts_and_honors_manual_metadata(scenario, monkeypatch, all_models):
    from backends.opencode import OpenCodeAdapter
    vendor, key, events, _ = scenario
    key.pop('sync_models')
    key['model_metadata'] = {'gpt-6.3-astra': {'context_window': 1234},
                             'manual': {'support_efforts': ['high', 'max']}}
    rows = [{'id': 'gpt-6.3-astra', 'capabilities': {'reasoning': {
        'supported': True, 'effort': ['low', 'high'], 'settings': {'secret': 'never persist'}}}},
        {'id': 'manual', 'reasoning_efforts': ['low']}, {'id': 'gpt-5.4', 'reasoning': False}]
    response = Mock(status_code=200)
    response.json.return_value = {'data': rows}
    session = Mock()
    session.get.return_value = response
    monkeypatch.setattr(providers, '_new_session', lambda: session)
    monkeypatch.setattr(health, 'scan_models_with_status', providers.scan_models_with_status)

    def refresh():
        if all_models:
            health.check_key_models(vendor['id'], key['id'])
        else:
            health.check_all_keys(only_due=True, quick=True)
            updates = health.update_keys_data_bulk.call_args.args[0][0]['updates']
            data._apply_key_fields(key, updates, vendor)
        return OpenCodeAdapter._models_map(key)

    models = refresh()
    assert models['gpt-6.3-astra']['capabilities']['reasoning']['effort'] == ['low', 'high']
    assert models['manual']['capabilities']['reasoning']['effort'] == ['high', 'max']
    assert models['gpt-5.4']['capabilities']['reasoning'] == {'supported': False}
    assert 'never persist' not in str(key)
    rows[:] = [{'id': 'gpt-6.3-astra'}]
    assert refresh()['gpt-6.3-astra']['capabilities']['reasoning']['effort'][-1] == 'max'
    assert key['model_metadata'] == {'gpt-6.3-astra': {'context_window': 1234}}
    assert session.get.call_count == 2

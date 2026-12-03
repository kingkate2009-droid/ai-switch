import copy

import pytest

from core import gateway as gw


def source_vendor():
    return {
        "id": "old-vendor",
        "name": "Portable Provider",
        "provider": "custom",
        "api_url": "https://provider.example/v1",
        "keys": [{"id": "old-key", "name": "Primary", "api_key": "secret-key", "enabled": True, "models": ["alpha"]}],
    }


@pytest.fixture
def backup_state(monkeypatch):
    from gateway_store_fixture import attach_transactions
    attach_transactions(monkeypatch, gw)
    store = {}
    vendor = {"id": "local-vendor", "name": "Portable Provider", "provider": "custom", "api_url": "https://provider.example/v1",
              "keys": [{"id": "local-key", "name": "Primary", "api_key": "secret-key", "enabled": True, "models": ["alpha"]}]}
    data = {"vendors": [vendor], "downstream_keys": [], "settings": {}, "backends": {}}
    monkeypatch.setattr(gw, "load_kv_payload", lambda key, default=None: copy.deepcopy(store.get(key, default)))
    monkeypatch.setattr(gw, "save_kv_payload", lambda key, value: store.__setitem__(key, copy.deepcopy(value)))
    monkeypatch.setattr(gw, "_load_data", lambda: data)
    monkeypatch.setattr(gw, "_save_data", lambda value: data.update(copy.deepcopy(value)))
    monkeypatch.setattr(gw, "get_vendor", lambda vendor_id: next((v for v in data["vendors"] if str(v["id"]) == str(vendor_id)), None))
    monkeypatch.setattr(gw, "get_key", lambda vendor_id, key_id: next((k for v in data["vendors"] if str(v["id"]) == str(vendor_id) for k in v["keys"] if str(k["id"]) == str(key_id)), None))
    monkeypatch.setattr(gw, "get_enabled_models", lambda key: list(key.get("models") or []))
    monkeypatch.setattr(gw, "effective_model_endpoints", lambda vendor, key, model: list(gw.PROTOCOLS))
    monkeypatch.setattr(gw, "find_vendor_for_import", lambda provider, api_url, name: next((v for v in data["vendors"] if v.get("api_url") == api_url or v.get("name") == name), None))
    return data, store


def portable_config():
    return {
        "version": 1,
        "downstream_keys": [{
            "id": "old-downstream", "name": "Portable Gateway", "enabled": True,
            "endpoint_types": ["openai"], "selected_models": ["alpha"], "auto_update": False,
            "routes": [{"vendor_id": "old-vendor", "key_id": "old-key", "models": ["alpha"], "endpoint_type": "openai"}],
        }],
        "groups": [{
            "id": "old-group", "name": "portable-main", "downstream_id": "old-downstream",
            "protocol": "openai_chat", "strategy": "priority", "members": [{"vendor_id": "old-vendor", "key_id": "old-key", "model": "alpha"}],
            "max_attempts": 2, "timeout_seconds": 30, "enabled": True,
        }],
    }


def test_export_config_excludes_secrets_and_runtime(backup_state):
    data, store = backup_state
    data["downstream_keys"] = [{"id": "1", "name": "Gateway", "api_key": "downstream-secret", "routes": [], "enabled": True}]
    store["gateway_groups"] = [{"id": "g", "name": "main", "downstream_id": "1", "members": []}]
    store["gateway_traces"] = [{"id": "trace", "prompt": "private"}]
    store["gateway_cooldowns"] = {"private": {"until": 9999999999}}
    result = gw.export_config()
    encoded = repr(result)
    assert "downstream-secret" not in encoded and "private" not in encoded
    assert result["downstream_keys"][0]["name"] == "Gateway"
    assert result["groups"][0]["id"] == "g"


def test_import_maps_vendor_key_and_preserves_allowlist(backup_state):
    data, store = backup_state
    result = gw.import_config(portable_config(), source_vendors=[source_vendor()])
    assert result["groups_imported"] == 1
    assert result["routes_omitted"] == 0
    downstream = data["downstream_keys"][0]
    assert downstream["api_key"].startswith("sk-aiswitch-")
    assert downstream["routes"][0]["vendor_id"] == "local-vendor"
    group = store["gateway_groups"][0]
    assert group["downstream_id"] == downstream["id"]
    assert group["members"] == [{"vendor_id": "local-vendor", "key_id": "local-key", "model": "alpha"}]
    assert gw.group_status(group, data)["valid"]


def test_policy_settings_survive_restore_and_invalid_limits_disable_group(backup_state):
    data, store = backup_state
    config = portable_config()
    row = config['groups'][0]
    row.update(strategy='weighted')
    row['members'][0].update(weight=4, max_concurrent=1)
    gw.import_config(config, source_vendors=[source_vendor()])
    restored, = gw.export_config()['groups']
    assert restored['strategy'] == 'weighted'
    assert restored['members'][0] == dict(vendor_id='local-vendor', key_id='local-key', model='alpha', weight=4, max_concurrent=1)
    row['members'][0]['max_concurrent'] = 'wrong'
    gw.import_config(config, source_vendors=[source_vendor()])
    assert not store['gateway_groups'][0]['enabled']
    assert gw.candidates(data['downstream_keys'][0], row['name'], row['protocol'])[1] == []


def test_missing_reference_is_imported_but_never_routable(backup_state):
    data, store = backup_state
    config = portable_config()
    config["groups"][0]["members"][0]["model"] = "missing-model"
    result = gw.import_config(config, source_vendors=[source_vendor()])
    assert result["groups_imported"] == 1 and result["groups_skipped"] == 1
    group = store["gateway_groups"][0]
    assert group["enabled"] is True
    assert not gw.group_status(group, data)["valid"]
    assert gw.candidates(data["downstream_keys"][0], "portable-main", "openai_chat")[1] == []


def test_invalid_client_model_import_is_visible_but_never_routable(backup_state):
    data, store = backup_state
    config = portable_config()
    config["groups"][0]["client_model"] = "not a model"
    result = gw.import_config(config, source_vendors=[source_vendor()])
    assert result["groups_imported"] == 1 and result["groups_skipped"] == 1
    group = store["gateway_groups"][0]
    assert group["client_model"] == "not a model"
    assert not gw.group_status(group, data)["valid"]
    assert gw.candidates(data["downstream_keys"][0], "not a model", "openai_chat")[1] == []


def test_conflicting_client_model_import_is_visible_but_never_routable(backup_state):
    data, store = backup_state
    existing = dict(portable_config()["groups"][0], id="existing", name="other-group", downstream_id="1", client_model="shared-model")
    store["gateway_groups"] = [existing]
    config = portable_config()
    config["groups"][0]["client_model"] = "shared-model"
    result = gw.import_config(config, source_vendors=[source_vendor()])
    assert result["groups_imported"] == 1 and result["groups_skipped"] == 1
    imported = next(row for row in store["gateway_groups"] if row["id"] != "existing")
    assert imported["invalid_reason"] == "client_model_conflict"
    assert not gw.group_status(imported, data)["valid"]


def test_replace_does_not_retain_old_runtime_state(backup_state):
    data, store = backup_state
    store["gateway_groups"] = [{"id": "old", "name": "old", "downstream_id": "old", "members": []}]
    store["gateway_traces"] = [{"id": "trace"}]
    store["gateway_cooldowns"] = {"cool": {"until": 9999999999}}
    gw.import_config(portable_config(), mode="replace", source_vendors=[source_vendor()])
    assert all(row["name"] != "old" for row in store["gateway_groups"])
    assert store["gateway_traces"] == [{"id": "trace"}]
    assert "cool" in store["gateway_cooldowns"]


def test_disabled_downstream_cannot_route_or_report_as_valid(backup_state):
    data, store = backup_state
    data["downstream_keys"] = [{
        "id": "1", "name": "Disabled Gateway", "enabled": False,
        "endpoint_types": ["openai"],
        "routes": [{"vendor_id": "local-vendor", "key_id": "local-key", "models": ["alpha"]}],
    }]
    group = {
        "id": "g", "name": "main", "downstream_id": "1", "protocol": "openai_chat",
        "members": [{"vendor_id": "local-vendor", "key_id": "local-key", "model": "alpha"}],
    }
    store["gateway_groups"] = [group]
    assert not gw.group_status(group, data)["valid"]
    assert gw.group_status(group, data)["reason"] == "downstream_key_disabled"
    assert gw.candidates(data["downstream_keys"][0], "main", "openai_chat") == (None, [])

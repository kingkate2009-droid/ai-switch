import copy

from core import data as data_module
from core import gateway as gateway_module


def test_full_backup_contains_gateway_config_but_not_gateway_runtime(monkeypatch):
    document = {
        "vendors": [{"id": "v", "name": "Provider", "keys": []}],
        "downstream_keys": [{"id": "1", "name": "Gateway", "api_key": "downstream-secret", "routes": []}],
        "settings": {}, "backends": {},
    }
    groups = [{"id": "g", "name": "main", "downstream_id": "1", "members": []}]
    runtime = {"gateway_traces": [{"id": "trace", "prompt": "secret prompt"}], "gateway_cooldowns": {"x": {"until": 9999999999}}}
    monkeypatch.setattr(data_module, "_load_data", lambda: copy.deepcopy(document))
    monkeypatch.setattr(gateway_module, "_load_data", lambda: copy.deepcopy(document))
    monkeypatch.setattr(gateway_module, "load_kv_payload", lambda key, default=None: copy.deepcopy(groups) if key == "gateway_groups" else copy.deepcopy(runtime.get(key, default)))
    payload = data_module.export_backup()
    gateway = payload["data"]["gateway"]
    assert gateway["downstream_keys"][0]["name"] == "Gateway"
    assert "api_key" not in gateway["downstream_keys"][0]
    assert gateway["groups"][0]["name"] == "main"
    assert "gateway_traces" not in gateway and "gateway_cooldowns" not in gateway
    assert "downstream-secret" not in repr(gateway)


def test_backup_gateway_config_is_optional_for_legacy_payload(monkeypatch):
    monkeypatch.setattr(data_module, "_load_data", lambda: {"vendors": [], "settings": {}, "backends": {}})
    monkeypatch.setattr(data_module, "_save_data", lambda value: None)
    result = data_module.import_backup({"data": {"vendors": [], "settings": {}, "backends": {}}}, mode="merge")
    assert result["mode"] == "merge"
    assert "groups_imported" not in result


def test_full_backup_merge_restores_gateway_after_vendor_key_remap(monkeypatch):
    from gateway_store_fixture import attach_transactions
    attach_transactions(monkeypatch, gateway_module)
    document = {"vendors": [], "downstream_keys": [], "settings": {}, "backends": {}}
    kv = {}

    monkeypatch.setattr(data_module, "_load_data", lambda: copy.deepcopy(document))
    monkeypatch.setattr(data_module, "_save_data", lambda value: document.update(copy.deepcopy(value)))
    monkeypatch.setattr(data_module, "_save_data_core", lambda value: document.update(copy.deepcopy(value)))
    monkeypatch.setattr(gateway_module, "_load_data", lambda: copy.deepcopy(document))
    monkeypatch.setattr(gateway_module, "_save_data", lambda value: document.update(copy.deepcopy(value)))
    monkeypatch.setattr(gateway_module, "load_kv_payload", lambda key, default=None: copy.deepcopy(kv.get(key, default)))
    monkeypatch.setattr(gateway_module, "save_kv_payload", lambda key, value: kv.__setitem__(key, copy.deepcopy(value)))
    monkeypatch.setattr(gateway_module, "get_vendor", lambda vendor_id: next((v for v in document["vendors"] if str(v.get("id")) == str(vendor_id)), None))
    monkeypatch.setattr(gateway_module, "get_key", lambda vendor_id, key_id: next((k for v in document["vendors"] if str(v.get("id")) == str(vendor_id) for k in v.get("keys") or [] if str(k.get("id")) == str(key_id)), None))
    monkeypatch.setattr(gateway_module, "get_enabled_models", lambda key: list(key.get("models") or []))
    monkeypatch.setattr(gateway_module, "effective_model_endpoints", lambda vendor, key, model: ["openai_chat", "openai_responses"])

    source = {
        "id": "old-vendor",
        "name": "Portable Provider",
        "provider": "custom",
        "api_url": "https://provider.example/v1",
        "keys": [{
            "id": "old-key",
            "name": "Primary",
            "api_key": "secret-key",
            "enabled": True,
            "models": ["alpha"],
        }],
    }
    payload = {
        "format": "ai-switch-backup",
        "version": 1,
        "data": {
            "vendors": [source],
            "settings": {},
            "backends": {},
            "gateway": {
                "version": 1,
                "downstream_keys": [{
                    "id": "old-downstream",
                    "name": "Portable Gateway",
                    "enabled": True,
                    "endpoint_types": ["openai"],
                    "selected_models": ["alpha"],
                    "auto_update": False,
                    "routes": [{
                        "vendor_id": "old-vendor",
                        "key_id": "old-key",
                        "models": ["alpha"],
                        "endpoint_type": "openai",
                    }],
                }],
                "groups": [{
                    "id": "old-group",
                    "name": "portable-main",
                    "downstream_id": "old-downstream",
                    "protocol": "openai_chat",
                    "strategy": "priority",
                    "members": [{
                        "vendor_id": "old-vendor",
                        "key_id": "old-key",
                        "model": "alpha",
                    }],
                    "max_attempts": 2,
                    "timeout_seconds": 30,
                    "enabled": True,
                }],
            },
        },
    }

    result = data_module.import_backup(payload, mode="merge")

    assert result["groups_imported"] == 1
    assert result["routes_omitted"] == 0, repr((result, document["vendors"], document["downstream_keys"]))
    assert len(document["vendors"]) == 1
    assert document["vendors"][0]["keys"][0]["api_key"] == "secret-key"
    downstream = document["downstream_keys"][0]
    route = downstream["routes"][0]
    assert route["vendor_id"] == document["vendors"][0]["id"]
    assert route["key_id"] == document["vendors"][0]["keys"][0]["id"]
    assert kv["gateway_groups"][0]["downstream_id"] == downstream["id"]
    assert gateway_module.group_status(kv["gateway_groups"][0], document)["valid"]


def test_import_transaction_rolls_back_gateway_configuration(monkeypatch):
    from gateway_store_fixture import attach_transactions
    attach_transactions(monkeypatch, gateway_module)
    document = {
        "vendors": [{
            "id": "1",
            "name": "Provider",
            "provider": "custom",
            "api_url": "https://provider.example/v1",
            "keys": [{"id": "1", "name": "Primary", "api_key": "secret-key", "models": ["alpha"], "enabled": True}],
        }],
        "downstream_keys": [{
            "id": "1", "name": "Original Gateway", "api_key": "local-secret", "enabled": True,
            "endpoint_types": ["openai"], "routes": [],
        }],
        "settings": {},
        "backends": {},
    }
    kv = {"gateway_groups": [{
        "id": "original-group", "name": "original", "downstream_id": "1",
        "protocol": "openai_chat", "strategy": "priority",
        "members": [{"vendor_id": "1", "key_id": "1", "model": "alpha"}],
    }]}

    monkeypatch.setattr(data_module, "_load_data", lambda: copy.deepcopy(document))
    monkeypatch.setattr(data_module, "_save_data", lambda value: document.update(copy.deepcopy(value)))
    monkeypatch.setattr(data_module, "_save_data_core", lambda value: document.update(copy.deepcopy(value)))
    monkeypatch.setattr(data_module, "load_kv_payload", lambda key, default=None: copy.deepcopy(kv.get(key, default)))
    monkeypatch.setattr(data_module, "save_kv_payload", lambda key, value: kv.__setitem__(key, copy.deepcopy(value)))
    monkeypatch.setattr(gateway_module, "_load_data", lambda: copy.deepcopy(document))
    monkeypatch.setattr(gateway_module, "_save_data", lambda value: document.update(copy.deepcopy(value)))
    monkeypatch.setattr(gateway_module, "load_kv_payload", lambda key, default=None: copy.deepcopy(kv.get(key, default)))
    monkeypatch.setattr(gateway_module, "save_kv_payload", lambda key, value: kv.__setitem__(key, copy.deepcopy(value)))
    monkeypatch.setattr(gateway_module, "get_vendor", lambda vendor_id: next((v for v in document["vendors"] if str(v.get("id")) == str(vendor_id)), None))
    monkeypatch.setattr(gateway_module, "get_key", lambda vendor_id, key_id: next((k for v in document["vendors"] if str(v.get("id")) == str(vendor_id) for k in v.get("keys") or [] if str(k.get("id")) == str(key_id)), None))
    monkeypatch.setattr(gateway_module, "get_enabled_models", lambda key: list(key.get("models") or []))
    monkeypatch.setattr(gateway_module, "find_vendor_for_import", lambda provider, api_url, name: next((v for v in document["vendors"] if v.get("api_url") == api_url or v.get("name") == name), None))

    with __import__("pytest").raises(RuntimeError):
        with data_module.import_transaction({"source": "gateway-test"}):
            document["downstream_keys"].append({"id": "2", "name": "Temporary"})
            kv["gateway_groups"] = []
            raise RuntimeError("abort import")

    assert [item["name"] for item in document["downstream_keys"]] == ["Original Gateway"]
    assert kv["gateway_groups"][0]["name"] == "original"

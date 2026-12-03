"""API round trips in the temporary HOME provided by conftest."""
from unittest.mock import Mock

import app as server
from backends.opencode import OpenCodeAdapter


def test_key_config_persistence_and_alias_isolation(monkeypatch):
    monkeypatch.setattr(server, "reconcile_all", Mock())
    monkeypatch.setattr(server, "reconcile_all_async", Mock())
    probe = Mock(side_effect=AssertionError("unexpected network probe"))
    monkeypatch.setattr(server, "check_key_health", probe)
    client = server.app.test_client()
    vendor = client.post('/api/vendors', json={
        "name": "manual-inventory-test", "api_url": "https://example.invalid/v1",
        "provider": "openai",
    }).get_json()
    vid = vendor['id']
    keys = []
    for idx in range(2):
        response = client.post(f'/api/vendors/{vid}/keys', json={
            "name": f"key-{idx}", "api_key": f"fake-{idx}",
            "fetch_models": False, "models": ["shared", " second ", "shared"],
            "skip_health_monitoring": True,
            "model_aliases": {"shared": f"Key {idx} alias"},
            "model_metadata": {"shared": {"input_modalities": ["text"], "tool_calling": True}},
        })
        assert response.status_code == 201
        keys.append(response.get_json()['key'])
    probe.assert_not_called()
    for idx, key in enumerate(keys):
        stored = server.get_key(vid, key['id'])
        assert stored['fetch_models'] is False
        assert stored['models'] == ['shared', 'second']
        assert stored['skip_health_monitoring'] is True
        assert stored['model_metadata']['shared']['tool_calling'] is True
        assert OpenCodeAdapter._models_map(stored)['shared']['name'] == f'Key {idx} alias'
    path = f"/api/vendors/{vid}/keys/{keys[0]['id']}"
    response = client.put(path, json={"model_aliases": {"shared": "", "second": "Other"}})
    assert response.status_code == 200
    assert response.get_json()['model_aliases'] == {"second": "Other"}
    assert server.get_key(vid, keys[1]['id'])['model_aliases']['shared'] == 'Key 1 alias'
    assert client.put(path, json={"model_aliases": []}).status_code == 400
    assert client.put(path, json={"fetch_models": "false"}).status_code == 400
    assert client.put(path, json={"model_metadata": []}).status_code == 400

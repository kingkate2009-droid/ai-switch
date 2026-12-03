"""Offline request preflight: no credential access, migration or dispatch."""
import copy
import json

import pytest

from core.account_request import request_preflight


@pytest.mark.parametrize("provider,kind,status,reason", [
    ("codex", "codex_login", "unverified", "stored_pool_contract_unverified"),
    ("claude", "claude_subscription", "restricted", "subscription_pool_use_restricted"),
    ("gemini", "gemini_cli", "restricted", "cli_pool_use_restricted"),
    ("grok", "grok_sso", "unverified", "stored_pool_contract_unverified"),
    ("claude", "claude_platform", "separate_integration_required", "independent_oauth_integration_required"),
    ("gemini", "gemini_api", "separate_integration_required", "independent_oauth_integration_required"),
])
def test_all_credential_contracts_block_dispatch(provider, kind, status, reason):
    body = {
        "provider": provider, "credential_kind": kind, "protocol": "openai_responses",
        "endpoint": "https://upstream.example.test/v1/responses", "audience": "private-audience",
        "scopes": ["private-scope"], "header_policy": "bearer", "refresh_method": "oauth_token_endpoint",
    }
    before = copy.deepcopy(body)
    result = request_preflight(body)
    assert body == before
    assert result["contract_status"] == status
    assert result["reason"] == reason
    assert result["adapter_registered"] is False
    assert result["dispatch_ready"] is False
    assert result["real_execution"] is False
    assert result["network_requests_made"] == 0
    assert all(result["checks"][name] == "unverified" for name in (
        "endpoint", "audience", "scopes", "header_policy", "refresh_method",
    ))
    assert result["checks"]["credential_provenance"] == "missing"
    encoded = json.dumps(result)
    for private in ("upstream.example.test", "private-audience", "private-scope"):
        assert private not in encoded


@pytest.mark.parametrize("provider,canonical,kind", [
    (" ChatGPT ", "codex", "codex_login"), ("anthropic", "claude", "claude_subscription"),
    ("google", "gemini", "gemini_cli"),
])
def test_provider_aliases_never_imply_independent_api_oauth(provider, canonical, kind):
    result = request_preflight({"provider": provider, "protocol": "openai_chat"})
    assert result["provider"] == canonical
    assert result["credential_kind"] == kind
    assert set(result["checks"].values()) == {"missing"}
    assert result["dispatch_ready"] is False


@pytest.mark.parametrize("body", [
    None, [], {}, {"provider": "codex"},
    {"provider": [], "protocol": "openai_chat"},
    {"provider": "unknown", "protocol": "openai_chat"},
    {"provider": "codex", "protocol": "invalid"},
    {"provider": "codex", "protocol": "openai_chat", "credential_kind": "gemini_api"},
    {"provider": "claude", "protocol": "openai_chat", "credential_kind": "invented"},
])
def test_invalid_identity_or_protocol_is_rejected(body):
    with pytest.raises(ValueError):
        request_preflight(body)


@pytest.mark.parametrize("field,value", [
    ("access_token", "do-not-echo-secret"), ("refresh_token", "do-not-echo-secret"),
    ("headers", {"Authorization": "Bearer do-not-echo-secret"}),
    ("verified", True), ("dispatch_ready", True), ("adapter_registered", True),
    ("credential_provenance", "verified"), ("application_registration", "verified"),
    ("billing_identity", "verified"),
    ("endpoint", "http://upstream.example.test"),
    ("endpoint", "https://user:do-not-echo-secret@upstream.example.test"),
    ("endpoint", "https://upstream.example.test?token=do-not-echo-secret"),
    ("endpoint", "https://upstream.example.test#fragment"),
    ("endpoint", "https://upstream.example.test:bad"),
    ("endpoint", "https://upstream.example.test:99999"),
    ("endpoint", "https://upstream.example.test\\other"),
    ("endpoint", "https://upstream.example.test/\n"),
    ("endpoint", "https://[broken"), ("endpoint", "x" * 2049),
    ("audience", []), ("scopes", "a b"), ("scopes", [None]),
    ("scopes", ["a b"]), ("scopes", ["a"] * 33),
    ("header_policy", {"Authorization": "do-not-echo-secret"}),
    ("refresh_method", "automatic"),
])
def test_credentials_claimed_verification_and_bad_metadata_are_rejected(field, value):
    with pytest.raises(ValueError) as exc:
        request_preflight({"provider": "codex", "protocol": "openai_chat", field: value})
    assert "do-not-echo-secret" not in str(exc.value)


def test_http_preflight_uses_no_account_or_execution_paths(tmp_path, monkeypatch):
    import app as app_module
    from core import account_adapters, account_oauth, account_pool, accounts, data, gateway

    legacy_path = tmp_path / "accounts.json"
    legacy_path.write_text('{"accounts": [{"id": "legacy", "access_token": "private-token"}]}')
    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", legacy_path)
    data.update_settings(read_only=True)
    before = data.load_kv_payload("accounts", {})
    legacy_before = legacy_path.read_bytes()

    def forbidden(*args, **kwargs):
        raise AssertionError("preflight attempted credential access or execution")

    for module, names in (
        (accounts, ("_load", "_save", "list_accounts", "get_account")),
        (account_oauth, ("ensure_fresh_token", "start_login")),
        (account_pool, ("refresh_and_store_singleflight",)),
        (account_adapters, ("switch",)), (gateway, ("dispatch",)),
    ):
        for name in names:
            monkeypatch.setattr(module, name, forbidden)

    client = app_module.app.test_client()
    monkeypatch.setattr(app_module, "_get_access_token", lambda: "preflight-admin")
    body = {"provider": "claude", "protocol": "anthropic_messages"}
    assert client.post("/api/accounts/pool/request-preflight", json=body).status_code == 401
    headers = {"X-AI-Switch-Token": "preflight-admin"}
    response = client.post("/api/accounts/pool/request-preflight", json=body, headers=headers)
    assert response.status_code == 200
    assert response.get_json()["dispatch_ready"] is False
    assert response.get_json()["read_only"] is True
    assert response.get_json()["credential_kind"] == "claude_subscription"
    assert "private-token" not in response.get_data(as_text=True)
    assert data.load_kv_payload("accounts", {}) == before
    assert legacy_path.read_bytes() == legacy_before


@pytest.mark.parametrize("body", [[], {}, {"provider": "codex", "protocol": "openai_chat", "verified": True}])
def test_http_invalid_preflight_is_400(body, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "_get_access_token", lambda: "")
    response = app_module.app.test_client().post("/api/accounts/pool/request-preflight", json=body)
    assert response.status_code == 400
    assert response.get_json()["dispatch_ready"] is False


def test_http_preflight_rejects_oversized_metadata_before_json_parse(monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "_get_access_token", lambda: "")
    payload = json.dumps({"provider": "codex", "protocol": "openai_chat", "audience": "x" * 9000})
    response = app_module.app.test_client().post(
        "/api/accounts/pool/request-preflight", data=payload, content_type="application/json",
    )
    assert response.status_code == 413
    assert response.get_json()["dispatch_ready"] is False

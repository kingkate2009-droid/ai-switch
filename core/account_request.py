"""Non-executing OAuth request-contract diagnostics.

Caller-supplied metadata is not evidence of credential provenance or provider
approval. No adapter is registered for dispatch here; adding one will require a
separate implementation and verification of its provider contract.
"""
from __future__ import annotations

from urllib.parse import urlsplit


_PROTOCOLS = frozenset({
    "openai_chat", "openai_responses", "anthropic_messages", "gemini_generate",
})
_PROVIDER_ALIASES = {"chatgpt": "codex", "anthropic": "claude", "google": "gemini"}
_DEFAULT_KINDS = {
    "codex": "codex_login", "claude": "claude_subscription",
    "gemini": "gemini_cli", "grok": "grok_sso",
}
# These are diagnostic classifications, not executable request adapters.
_CONTRACTS = {
    "codex_login": ("codex", "unverified", "stored_pool_contract_unverified"),
    "claude_subscription": ("claude", "restricted", "subscription_pool_use_restricted"),
    "gemini_cli": ("gemini", "restricted", "cli_pool_use_restricted"),
    "grok_sso": ("grok", "unverified", "stored_pool_contract_unverified"),
    "claude_platform": ("claude", "separate_integration_required", "independent_oauth_integration_required"),
    "gemini_api": ("gemini", "separate_integration_required", "independent_oauth_integration_required"),
}
_REQUIREMENTS = (
    "endpoint", "audience", "scopes", "header_policy", "refresh_method",
    "credential_provenance", "application_registration", "billing_identity",
)
_FIELDS = frozenset({"provider", "credential_kind", "protocol", *_REQUIREMENTS[:5]})
_HEADER_POLICIES = frozenset({"bearer", "caller_passthrough", "provider_specific"})
_REFRESH_METHODS = frozenset({"client_managed", "oauth_token_endpoint", "workload_identity", "none"})


def _text(body: dict, key: str, *, required: bool = False, limit: int = 256) -> str:
    value = body.get(key, "")
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(f"invalid {key}")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{key} is required")
    return value


def request_preflight(body: dict) -> dict:
    """Validate metadata shape and report unresolved contracts, without I/O.

    Reject credential/authorization fields rather than reflecting them. Even
    complete, syntactically valid metadata cannot enable dispatch or establish
    that a stored CLI credential belongs to an independent API OAuth product.
    """
    if not isinstance(body, dict):
        raise ValueError("JSON object required")
    if body.keys() - _FIELDS:
        raise ValueError("unsupported metadata fields; credentials and verification flags are not accepted")
    provider = _text(body, "provider", required=True).lower()
    provider = _PROVIDER_ALIASES.get(provider, provider)
    if provider not in _DEFAULT_KINDS:
        raise ValueError("unsupported provider")
    kind = _text(body, "credential_kind") or _DEFAULT_KINDS[provider]
    contract = _CONTRACTS.get(kind)
    if contract is None or contract[0] != provider:
        raise ValueError("credential_kind does not match provider")
    protocol = _text(body, "protocol", required=True)
    if protocol not in _PROTOCOLS:
        raise ValueError("unsupported protocol")

    endpoint = _text(body, "endpoint", limit=2048)
    if endpoint:
        try:
            url = urlsplit(endpoint)
            valid = (
                url.scheme == "https" and bool(url.hostname)
                and url.username is None and url.password is None
                and not url.query and not url.fragment
                and not any(c.isspace() for c in endpoint) and "\\" not in endpoint
            )
            # Accessing port also checks invalid and out-of-range port syntax.
            url.port
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("endpoint must be an HTTPS URL without credentials, query or fragment")
    audience = _text(body, "audience")
    scopes = body.get("scopes", [])
    if (not isinstance(scopes, list) or len(scopes) > 32
            or any(not isinstance(s, str) or not s or len(s) > 256
                   or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in s) for s in scopes)):
        raise ValueError("scopes must be a list of at most 32 nonempty scope strings")
    header_policy = _text(body, "header_policy")
    if header_policy and header_policy not in _HEADER_POLICIES:
        raise ValueError("unsupported header_policy")
    refresh_method = _text(body, "refresh_method")
    if refresh_method and refresh_method not in _REFRESH_METHODS:
        raise ValueError("unsupported refresh_method")

    supplied = {
        "endpoint": bool(endpoint), "audience": bool(audience), "scopes": bool(scopes),
        "header_policy": bool(header_policy), "refresh_method": bool(refresh_method),
    }
    return {
        "provider": provider,
        "credential_kind": kind,
        "protocol": protocol,
        "metadata_valid": True,
        "contract_status": contract[1],
        "reason": contract[2],
        "checks": {name: "unverified" if supplied.get(name) else "missing" for name in _REQUIREMENTS},
        "adapter_registered": False,
        "dispatch_ready": False,
        "read_only": True,
        "real_execution": False,
        "network_requests_made": 0,
    }

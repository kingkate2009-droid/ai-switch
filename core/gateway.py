"""Scoped model groups, bounded failover and request traces for the public gateway."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import secrets
import threading
import time
import uuid
import weakref
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from core.data import (
    _load_data,
    _save_data,
    load_kv_payload,
    edit_kv_payload,
    save_kv_payload,
    get_vendor,
    get_key,
    get_enabled_models,
    find_vendor_for_import,
)
from core.endpoints import EXTENSION_BUCKETS, effective_model_endpoints, model_capability_record, request_capability_match, request_requirements
from core.gateway_protocols import UnsupportedConversion, convert_request, decode_response, encode_response, response_events, usage_tokens
from core.gateway_policy import member_options, rank_policy, reserve
from core import gateway_state, model_guard
from core import gateway_budget as budget

PROTOCOLS = {"openai_chat": "chat/completions", "openai_responses": "responses", "anthropic_messages": "messages", "gemini_generate": "models"}
MEDIA_PROTOCOLS = {'openai_images':'image', 'openai_videos':'video', 'openai_audio':'audio'}
log = logging.getLogger(__name__)


_CLIENT_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")


def groups():
    return load_kv_payload("gateway_groups", [])


def exposed_model(group):
    """Return the client-facing model ID, with legacy name compatibility."""
    if not isinstance(group, dict):
        return ""
    if "client_model" in group:
        return group.get("client_model") if isinstance(group.get("client_model"), str) else ""
    return str(group.get("name") or "")


def valid_client_model(value):
    return isinstance(value, str) and bool(_CLIENT_MODEL_RE.fullmatch(value))


def _group_config_rows():
    """Export only routing configuration; traces and cooldowns are runtime state."""
    return [
        {
            k: group.get(k)
            for k in ("id", "name", "client_model", "downstream_id", "protocol", "strategy", "members",
                      "max_attempts", "timeout_seconds", "enabled", "compress_tool_results", "allow_fusion", "daily_budget", "mask_contacts", "intent_usd")
            if k in group
        }
        for group in groups()
        if isinstance(group, dict)
    ]


def export_config() -> dict:
    """Return portable gateway configuration without secrets or runtime state."""
    data = _load_data()
    downstream = []
    for item in data.get("downstream_keys") or []:
        if not isinstance(item, dict):
            continue
        downstream.append({
            k: item.get(k)
            for k in ("id", "name", "enabled", "endpoint_types", "selected_models", "auto_update",
                      "notes", "model_prices", "daily_budget")
            if k in item
        })
        downstream[-1]["routes"] = [
            {
                k: route.get(k)
                for k in ("vendor_id", "key_id", "vendor_name", "key_name", "provider",
                          "api_url", "endpoint_type", "models")
                if k in route
            }
            for route in item.get("routes") or []
            if isinstance(route, dict)
        ]
    return {
        "version": 1,
        "downstream_keys": downstream,
        "groups": _group_config_rows(),
    }


def _member_key(data, vendor_id, key_id):
    for vendor in data.get("vendors") or []:
        if str(vendor.get("id")) != str(vendor_id):
            continue
        for key in vendor.get("keys") or []:
            if str(key.get("id")) == str(key_id):
                return vendor, key
    return None, None


def group_status(group, data=None):
    """Explain stale/missing references while leaving dispatch fail-closed."""
    data = data or _load_data()
    downstream = next((item for item in data.get("downstream_keys") or []
                       if str(item.get("id")) == str(group.get("downstream_id"))), None)
    if not downstream:
        return {"valid": False, "reason": "downstream_key_missing", "missing": []}
    if downstream.get("enabled") is False:
        return {"valid": False, "reason": "downstream_key_disabled", "missing": []}
    if group.get("client_model") is not None and not valid_client_model(group.get("client_model")):
        return {"valid": False, "reason": "invalid_client_model", "missing": []}
    if group.get("invalid_reason"):
        return {"valid": False, "reason": str(group["invalid_reason"]), "missing": []}
    routes = {
        (str(route.get("vendor_id")), str(route.get("key_id")), str(model))
        for route in downstream.get("routes") or []
        for model in route.get("models") or []
    }
    missing = []
    blocked = model_guard.blocked_scopes()
    for member in group.get("members") or []:
        if not isinstance(member, dict):
            missing.append({"vendor_id": "", "key_id": "", "model": "", "reason": "invalid_member"})
            continue
        vendor_id, key_id, model = (str(member.get(k) or "") for k in ("vendor_id", "key_id", "model"))
        vendor, key = _member_key(data, vendor_id, key_id)
        if not vendor or not key:
            reason = "upstream_reference_missing"
        elif vendor.get("archived") or vendor.get("enabled") is False or key.get("archived") or key.get("enabled") is False:
            reason = "upstream_disabled"
        elif model_guard.scope(vendor_id, model) in blocked:
            reason = 'model_quarantined'
        elif model not in get_enabled_models(key):
            reason = "model_unavailable"
        elif (vendor_id, key_id, model) not in routes:
            reason = "route_missing"
        else:
            continue
        missing.append({"vendor_id": vendor_id, "key_id": key_id, "model": model, "reason": reason})
    if not missing:
        return {"valid": True, "reason": "", "missing": []}
    return {"valid": False, "reason": "members_unavailable", "missing": missing}


def _import_downstream_config(data, source):
    """Merge downstream keys and remap their IDs without importing secrets."""
    current = data.setdefault("downstream_keys", [])
    by_source = {}
    by_name = {str(item.get("name", "")).strip().casefold(): item for item in current if isinstance(item, dict)}
    for incoming in source or []:
        if not isinstance(incoming, dict):
            continue
        name = str(incoming.get("name") or "downstream").strip()[:80] or "downstream"
        old_id = str(incoming.get("id") or "")
        # IDs are local counters and can collide across installations. Match
        # by stable human name; never import or overwrite the local API secret.
        target = by_name.get(name.casefold())
        if target is None:
            target = {
                "id": str(max((int(item.get("id", 0)) for item in current if str(item.get("id", "")).isdigit()), default=0) + 1),
                "api_key": "sk-aiswitch-" + secrets.token_urlsafe(32),
                "routes": [],
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            current.append(target)
        for key in ("name", "enabled", "endpoint_types", "selected_models", "auto_update", "notes", "model_prices"):
            if key in incoming:
                target[key] = incoming[key]
        if 'daily_budget' in incoming:
            target['daily_budget'] = budget.policy(incoming['daily_budget'])
        target["updated_at"] = datetime.now(timezone.utc).isoformat()
        if old_id:
            by_source[old_id] = str(target["id"])
        by_name[name.casefold()] = target
    _save_data(data)
    return by_source


def _portable_inventory_map(source_vendors, data):
    """Map backup vendor/key IDs to this installation through URL and secret."""
    vendor_map, key_map = {}, {}
    for source_vendor in source_vendors or []:
        if not isinstance(source_vendor, dict):
            continue
        target = find_vendor_for_import(
            str(source_vendor.get("provider") or "custom"),
            str(source_vendor.get("api_url") or ""),
            str(source_vendor.get("name") or ""),
        )
        if not target:
            continue
        old_vendor = str(source_vendor.get("id") or "")
        new_vendor = str(target.get("id") or "")
        if old_vendor:
            vendor_map[old_vendor] = new_vendor
        source_keys = {str(k.get("id")): k for k in source_vendor.get("keys") or [] if isinstance(k, dict)}
        target_vendor = next((v for v in data.get("vendors") or [] if str(v.get("id")) == new_vendor), None)
        target_keys = {str(k.get("api_key") or "").strip(): str(k.get("id"))
                       for k in (target_vendor or {}).get("keys") or [] if k.get("api_key")}
        for old_key, source_key in source_keys.items():
            secret = str(source_key.get("api_key") or "").strip()
            if secret and secret in target_keys:
                key_map[(old_vendor, old_key)] = target_keys[secret]
    return vendor_map, key_map


def _import_downstream_routes(data, source, downstream_map, vendor_map, key_map):
    """Restore route allowlists using only locally resolved vendor/key identities."""
    by_id = {str(item.get("id")): item for item in data.get("downstream_keys") or []}
    omitted = 0
    for incoming in source or []:
        if not isinstance(incoming, dict):
            continue
        target = by_id.get(downstream_map.get(str(incoming.get("id") or "")))
        if not target:
            continue
        routes = []
        for route in incoming.get("routes") or []:
            if not isinstance(route, dict):
                continue
            old_vendor, old_key = str(route.get("vendor_id") or ""), str(route.get("key_id") or "")
            new_vendor = vendor_map.get(old_vendor)
            new_key = key_map.get((old_vendor, old_key))
            vendor, key = _member_key(data, new_vendor, new_key) if new_vendor and new_key else (None, None)
            models = [str(model) for model in route.get("models") or [] if str(model)]
            if not vendor or not key or not models:
                omitted += 1
                continue
            models = [model for model in models if model in get_enabled_models(key)]
            if not models:
                omitted += 1
                continue
            routes.append({
                "vendor_id": str(vendor["id"]),
                "key_id": str(key["id"]),
                "vendor_name": vendor.get("name", ""),
                "key_name": key.get("name", ""),
                "provider": vendor.get("provider", ""),
                "api_url": vendor.get("api_url", ""),
                "endpoint_type": route.get("endpoint_type") or vendor.get("endpoint_type") or "openai",
                "models": models,
            })
        target["routes"] = routes
        target["route_source_count"] = len(routes)
        target["route_model_count"] = len({model for route in routes for model in route.get("models") or []})
    _save_data(data)
    return omitted


def _remap_group_config(data, source_groups, downstream_map, vendor_map=None, key_map=None, *, replace=False):
    with edit_kv_payload('gateway_groups', []) as existing:
        if replace:
            existing.clear()
        return _merge_group_rows(existing, data, source_groups, downstream_map, vendor_map, key_map)


def _merge_group_rows(existing, data, source_groups, downstream_map, vendor_map, key_map):
    """Import groups with portable identity mapping; unresolved members stay visibly invalid."""
    vendor_map, key_map = vendor_map or {}, key_map or {}
    imported, skipped = [], []
    for incoming in source_groups or []:
        if not isinstance(incoming, dict):
            continue
        old_downstream = str(incoming.get("downstream_id") or "")
        downstream_id = downstream_map.get(old_downstream, old_downstream)
        downstream = next((item for item in data.get("downstream_keys") or [] if str(item.get("id")) == downstream_id), None)
        if not downstream:
            skipped.append({"name": incoming.get("name", ""), "reason": "downstream_key_missing"})
            continue
        members = incoming.get("members")
        if not isinstance(members, list) or not members:
            skipped.append({"name": incoming.get("name", ""), "reason": "members_missing"})
            continue
        clean_members = []
        invalid_options = False
        for member in members:
            if not isinstance(member, dict):
                clean_members.append({"vendor_id": "", "key_id": "", "model": "", "invalid_reason": "invalid_member"})
                continue
            old_vendor = str(member.get("vendor_id") or "")
            old_key = str(member.get("key_id") or "")
            try:
                options = member_options(member)
            except ValueError:
                invalid_options = True
                options = {}
            clean_members.append({
                **options,
                "vendor_id": vendor_map.get(old_vendor, old_vendor),
                "key_id": key_map.get((old_vendor, old_key), old_key),
                "model": str(member.get("model") or ""),
            })
        row = dict(incoming)
        if 'daily_budget' in row:
            row['daily_budget'] = budget.policy(row['daily_budget'])
        if row.get('compress_tool_results') is not True:
            row.pop('compress_tool_results', None)
        row.pop("invalid_reason", None)
        if invalid_options:
            row.update(enabled=False, invalid_reason='invalid_member')
        row["downstream_id"] = downstream_id
        row["members"] = clean_members
        if "client_model" in incoming:
            # Keep malformed imported IDs visible so status/dispatch fail closed;
            # silently falling back would hide a damaged portable configuration.
            row["client_model"] = incoming.get("client_model")
        prior = next((item for item in existing
                      if item.get("downstream_id") == downstream_id and item.get("name") == row.get("name")), None)
        exposed = exposed_model(row)
        route_models = {str(model) for route in downstream.get("routes") or [] for model in route.get("models") or []}
        conflicting = next((item for item in existing
                            if item is not prior and item.get("downstream_id") == downstream_id
                            and (item.get("name") == exposed or exposed_model(item) == row.get("name")
                                 or exposed_model(item) == exposed)), None)
        if (valid_client_model(exposed) and exposed in route_models) or conflicting:
            row["invalid_reason"] = "client_model_conflict"
        row["id"] = uuid.uuid4().hex
        if prior:
            existing.remove(prior)
        existing.append(row)
        status = group_status(row, data)
        if not status["valid"]:
            skipped.append({"name": row.get("name", ""), "reason": status["reason"], "missing": status["missing"][:32], "imported_inactive": True})
        imported.append(row["name"])
    return {"groups_imported": len(imported), "groups_skipped": len(skipped), "groups_skipped_items": skipped}


def import_config(config: dict, *, mode="merge", source_vendors=None) -> dict:
    """Import gateway configuration, never import traces/cooldowns or upstream secrets."""
    if not isinstance(config, dict):
        raise ValueError("invalid gateway configuration")
    mode = str(mode or "merge").lower()
    if mode not in ("merge", "replace"):
        raise ValueError("gateway config mode must be merge or replace")
    body = config.get("gateway") if isinstance(config.get("gateway"), dict) else config
    if not isinstance(body, dict):
        raise ValueError("invalid gateway configuration")
    data = _load_data()
    if mode == "replace":
        data["downstream_keys"] = []
        _save_data(data)
        data = _load_data()
    downstream_map = _import_downstream_config(data, body.get("downstream_keys") or [])
    data = _load_data()
    vendor_map, key_map = _portable_inventory_map(source_vendors or [], data)
    omitted_routes = _import_downstream_routes(
        data, body.get("downstream_keys") or [], downstream_map, vendor_map, key_map,
    )
    # Keep the imported route allowlist exactly. Rebuilding here could add every
    # currently healthy model and silently widen permissions; a later explicit
    # rebuild follows the downstream key's normal auto_update policy.
    data = _load_data()
    result = _remap_group_config(data, body.get("groups") or [], downstream_map, vendor_map, key_map, replace=mode == 'replace')
    result.update({"mode": mode, "downstream_keys_imported": len(downstream_map), "routes_omitted": omitted_routes})
    return result


def save_group(body, group_id=None):
    from core.downstream import get_downstream_key
    if not isinstance(body, dict):
        raise ValueError("Expected an object")
    name = body.get("name", "")
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", name):
        raise ValueError("Use 1–80 letters, numbers, dots, underscores or hyphens for the model name")
    client_model = body.get("client_model", name)
    if not valid_client_model(client_model):
        raise ValueError("Client model ID must start with a letter or number and contain only letters, numbers, dots, underscores, colons, slashes or hyphens")
    downstream_id = str(body.get("downstream_id", ""))
    downstream = get_downstream_key(downstream_id)
    if not downstream:
        raise ValueError("Select an existing downstream key")
    protocol = body.get("protocol", "openai_chat")
    strategy = body.get("strategy", "priority")
    if type(body.get('compress_tool_results', False)) is not bool:
        raise ValueError('compress_tool_results must be a boolean')
    if type(body.get('allow_fusion', False)) is not bool or (body.get('allow_fusion') and protocol != 'openai_chat'):
        raise ValueError('Fusion requires a Chat Completions group')
    if (protocol not in PROTOCOLS and protocol not in MEDIA_PROTOCOLS) or strategy not in ("priority", "round_robin", "sticky", "low_latency", "low_cost", "quality", "weighted", "ai_advisor", "intent"):
        raise ValueError("Invalid protocol or strategy")
    if protocol in MEDIA_PROTOCOLS and strategy != 'priority':
        raise ValueError('Media groups use priority order')
    bucket = MEDIA_PROTOCOLS.get(protocol) or ("anthropic" if protocol == "anthropic_messages" else "openai")
    if bucket not in downstream.get("endpoint_types", ["openai"]):
        raise ValueError("Downstream key does not allow this protocol")
    members = body.get("members")
    if not isinstance(members, list) or not 1 <= len(members) <= 32:
        raise ValueError("Select 1–32 members")
    cleaned = []
    for m in members:
        if not isinstance(m, dict) or any(not isinstance(m.get(f), str) or not m[f] or len(m[f]) > 200 for f in ("vendor_id", "key_id", "model")):
            raise ValueError("Invalid group member")
        row = {f: m[f] for f in ("vendor_id", "key_id", "model")}
        options = member_options(m)
        if not any(all(existing[k] == v for k, v in row.items()) for existing in cleaned):
            cleaned.append(dict(row, **options))
    try:
        attempts = int(body.get("max_attempts", 3))
        timeout = int(body.get("timeout_seconds", 60))
    except (ValueError, TypeError):
        raise ValueError("Invalid attempt limit or timeout") from None
    if not 1 <= attempts <= 8 or not 5 <= timeout <= 180:
        raise ValueError("Attempts must be 1–8; timeout must be 5–180 seconds")
    allowed = {(str(r.get("vendor_id")), str(r.get("key_id")), model) for r in downstream.get("routes", []) for model in r.get("models", [])}
    if any((m["vendor_id"], m["key_id"], m["model"]) not in allowed for m in cleaned):
        raise ValueError("Members must belong to this downstream key's routes; rebuild routes if needed")
    for member in cleaned:
        vendor, key = get_vendor(member["vendor_id"]), get_key(member["vendor_id"], member["key_id"])
        accepted = {protocol} if protocol in MEDIA_PROTOCOLS else set(PROTOCOLS)
        if not vendor or not key or not accepted.intersection(effective_model_endpoints(vendor, key, member["model"])):
            raise ValueError("Every member must support a gateway protocol")
        if strategy == 'ai_advisor' and member.get('advisor') and 'openai_chat' not in effective_model_endpoints(vendor,key,member['model']):
            raise ValueError('Decision member must support Chat Completions')
    if strategy == 'ai_advisor' and (protocol != 'openai_chat' or sum(bool(m.get('advisor')) for m in cleaned) != 1):
        raise ValueError('Choose one decision member in a Chat Completions group')
    route_models = {str(model) for r in downstream.get("routes", []) for model in r.get("models", [])}
    if name in route_models or client_model in route_models:
        raise ValueError("Group name conflicts with a real model ID")
    with edit_kv_payload('gateway_groups', []) as items:
        if group_id and not any(g["id"] == group_id for g in items):
            raise LookupError("Group not found")
        if any(g["name"] == name and g["downstream_id"] == downstream_id and g["id"] != group_id for g in items):
            raise ValueError("Group name already exists for this downstream key")
        for existing in items:
            if existing.get("id") == group_id or existing.get("downstream_id") != downstream_id:
                continue
            existing_ids = {str(existing.get("name") or ""), exposed_model(existing)}
            if name in existing_ids or client_model in existing_ids:
                raise ValueError("Client model ID already exists for this downstream key")
        row = dict(id=group_id or uuid.uuid4().hex, name=name, downstream_id=downstream_id,
                   protocol=protocol, strategy=strategy, members=cleaned, max_attempts=attempts,
                   timeout_seconds=timeout, enabled=body.get("enabled", True) is not False)
        if client_model != name:
            row["client_model"] = client_model
        previous = next((g for g in items if g['id'] == group_id), {})
        privacy = body.get('mask_contacts', previous.get('mask_contacts', False))
        if type(privacy) is not bool or (privacy and (protocol != 'openai_chat' or body.get('allow_fusion'))):
            raise ValueError('Contact masking requires a Chat Completions group without Fusion')
        if privacy:
            row['mask_contacts'] = True
        if strategy == 'intent':
            if protocol != 'openai_chat' or body.get('allow_fusion'):
                raise ValueError('Intent routing requires a Chat Completions group without Fusion')
            row['intent_usd'] = budget.policy({'usd': body.get('intent_usd', previous.get('intent_usd'))})['usd']
        daily = budget.policy(body.get('daily_budget', previous.get('daily_budget', {})))
        if daily:
            row['daily_budget'] = daily
        if body.get('compress_tool_results') is True:
            row['compress_tool_results'] = True
        if body.get('allow_fusion') is True:
            row['allow_fusion'] = True
        items[:] = [g for g in items if g['id'] != row['id']] + [row]
        return row


def delete_group(group_id):
    with edit_kv_payload('gateway_groups', []) as items:
        items[:] = [g for g in items if g['id'] != group_id]


def candidates(downstream, model, protocol):
    """Exact model IDs and live permissions; group names never bypass key scope."""
    if downstream.get("enabled") is False:
        return None, []
    group = next((g for g in groups() if g["downstream_id"] == str(downstream["id"])
                  and exposed_model(g) == model), None)
    if group and (not group["enabled"] or group["protocol"] != protocol or not valid_client_model(exposed_model(group))):
        return group, []
    bucket = EXTENSION_BUCKETS.get(protocol) or MEDIA_PROTOCOLS.get(protocol) or ("anthropic" if protocol == "anthropic_messages" else "openai")
    if bucket not in downstream.get("endpoint_types", ["openai"]):
        return group, []
    members = group["members"] if group else [dict(vendor_id=str(r["vendor_id"]), key_id=str(r["key_id"]), model=model)
        for r in downstream.get("routes", []) if model in r.get("models", [])]
    allowed = {(str(r["vendor_id"]), str(r["key_id"]), mid) for r in downstream.get("routes", [])
               if (protocol not in EXTENSION_BUCKETS and r.get('endpoint_type') not in EXTENSION_BUCKETS.values())
               or r.get('endpoint_type') == bucket for mid in r.get("models", [])}
    from core.health_checker import get_all_health_status
    from core.data import get_settings
    health = get_all_health_status() or {}
    monitoring = get_settings().get("health_check_enabled", True)
    blocked = model_guard.blocked_scopes()
    out, seen = [], set()
    for m in members:
        ident = (m["vendor_id"], m["key_id"], m["model"])
        if ident not in allowed or ident in seen or model_guard.scope(ident[0], ident[2]) in blocked:
            continue
        seen.add(ident)
        v, k = get_vendor(m["vendor_id"]), get_key(m["vendor_id"], m["key_id"])
        if not v or not k or v.get("enabled") is False or v.get("archived") or k.get("archived") or k.get("enabled") is False or not k.get("api_key"):
            continue
        if monitoring and not k.get("skip_health_monitoring") and (health.get(m["vendor_id"] + ":" + m["key_id"]) or {}).get("healthy") is False:
            continue
        supported = effective_model_endpoints(v, k, m["model"])
        endpoints = [p for p in ([protocol] if protocol in MEDIA_PROTOCOLS or protocol in EXTENSION_BUCKETS else PROTOCOLS) if p in supported]
        if m["model"] not in get_enabled_models(k) or not endpoints:
            continue
        out.append(dict(m, vendor=v, key=k, upstream_protocols=([protocol] if protocol in endpoints else []) + [p for p in endpoints if p != protocol]))
    return group, out


def identity(member):
    return json.dumps([member["vendor_id"], member["key_id"], member["model"]], separators=(",", ":"))


def order_members(group, members, downstream_id, session):
    if not group or not members:
        return members, None
    scope = group["id"]
    session_key = (scope, downstream_id, hashlib.sha256(session.encode()).hexdigest()) if session else None
    if group['strategy'] == 'round_robin':
        index = gateway_state.next_turn(('round_robin', scope), len(members))
        return members[index:] + members[:index], None
    if group['strategy'] == 'sticky' and session_key:
        chosen = gateway_state.binding(session_key)
        return sorted(members, key=lambda m: identity(m) != chosen), session_key
    return members, None


def cooldowns():
    rows = load_kv_payload("gateway_cooldowns", {})
    return {k: v for k, v in rows.items() if v["until"] > time.time()}


def classify(status):
    if status == 429:
        return "rate_limit", True, 30
    if status in (401, 402, 403):
        return "credential", True, 300
    if status in (404, 405):
        return "model_unavailable", True, 60
    if status in (408, 500, 502, 503, 504):
        return "upstream_unavailable", True, 15
    return "invalid_request" if 400 <= status < 500 else "upstream_error", False, 0


def classify_upstream_error(status, body=None):
    """Classify a bounded structured provider error without persisting its text."""
    body = body if isinstance(body, dict) else {}
    error = body.get("error") if isinstance(body.get("error"), dict) else body
    code = " ".join(str(error.get(field) or "") for field in ("code", "type", "status")).lower()
    message = str(error.get("message") or "").lower()
    marker = " ".join((code, message))
    if status in (400, 413) and any(token in marker for token in (
        "context_length", "context length", "maximum context", "max context",
        "too many tokens", "prompt is too long", "input is too long",
    )):
        return "context_length", True, 0
    if status == 429 and any(token in marker for token in (
        "insufficient_quota", "quota_exceeded", "billing_hard_limit", "credit balance",
        "quota exhausted",
    )):
        return "quota_exhausted", True, 300
    if status == 402:
        return "quota_exhausted", True, 300
    if status in (401, 403):
        if any(token in marker for token in ("model_not_found", "model_not_available", "model access", "model_permission", "permission to use model")):
            return "model_permission", True, 60
        if any(token in marker for token in ("rate_limit", "rate limit", "too many requests")):
            return "rate_limit", True, 30
        if status == 403 and any(token in marker for token in ("quota", "billing", "insufficient_funds", "payment required")):
            return "quota_exhausted", True, 300
        return "credential", True, 300
    if status == 413:
        return "request_too_large", False, 0
    return classify(status)


def _read_error_body(response, deadline, limit=64 * 1024):
    """Read only a small error document within the request's existing deadline."""
    from core.gateway_transport import GatewayCancelled
    body = bytearray()
    try:
        for chunk in response_chunks(response):
            if time.monotonic() >= deadline or len(body) + len(chunk) > limit:
                break
            body.extend(chunk)
    except (TimeoutError, GatewayCancelled):
        raise
    except Exception:
        pass
    try:
        value = json.loads(body)
    except (ValueError, UnicodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _context_limit(member):
    try:
        record = model_capability_record(member.get("vendor"), member.get("key"), member["model"])
        value = (record.get("limits", {}).get("context_window") or {}).get("value")
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


class GatewayResponseError(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def cool(member, seconds, reason, retry_after=None):
    if not seconds:
        return None
    if retry_after:
        try:
            seconds = max(seconds, float(retry_after))
        except (ValueError, TypeError):
            try:
                seconds = max(seconds, parsedate_to_datetime(retry_after).timestamp() - time.time())
            except (ValueError, TypeError, OverflowError):
                pass
    until = time.time() + min(seconds, 86400)
    with edit_kv_payload('gateway_cooldowns', {}) as rows:
        now = time.time()
        for key in [k for k, v in rows.items() if v['until'] <= now]:
            del rows[key]
        key = identity(member)
        if key in rows and rows[key]['until'] >= until:
            return rows[key]['until']
        rows[key] = dict(vendor_id=member["vendor_id"], key_id=member["key_id"], model=member["model"], reason=reason, until=until)
    return until


def traces():
    return load_kv_payload("gateway_traces", [])


class _LiveRequest:
    """Owned by the dispatch/stream until finish, never by the observation API."""
    def __init__(self, trace, started):
        self.id = trace['id']
        self.started = started
        self.model = trace['requested_model']
        self.client = trace['client_source']
        self.tool = trace['client_tool']

    def attempting(self, number, attempt, tick):
        with _live_lock:
            self.tick = tick
            self.member = {k: attempt[k] for k in ('vendor_id', 'key_id', 'model', 'upstream_protocol')}
            self.number = number
            _live[self.id] = self

    def close(self):
        with _live_lock:
            _live.pop(self.id, None)


_live_lock = threading.Lock()
_live = weakref.WeakValueDictionary()


def active_requests():
    with _live_lock:
        now = time.monotonic()
        rows = sorted(_live.values(), key=lambda row: row.started, reverse=True)
        return dict(scope='process', total=len(rows), items=[dict(
            id=r.id, requested_model=r.model, client_source=r.client, client_tool=r.tool, attempt_number=r.number, member=dict(r.member),
            elapsed_ms=round((now - r.started) * 1000), attempt_elapsed_ms=round((now - r.tick) * 1000),
        ) for r in rows[:100]])


def record_trace(trace):
    # Only our structured metadata is persisted: no prompts, credentials or raw errors.
    with edit_kv_payload('gateway_traces', []) as rows:
        rows[:] = [trace] + rows[:499]


def response_chunks(response):
    """read1 preserves incremental delivery for both chunked and unchunked SSE."""
    raw = getattr(response, "raw", None)
    guard = getattr(response, "gateway_guard", None)
    if raw is not None and callable(getattr(raw, "read1", None)):
        while True:
            if guard:
                guard.check()
            try:
                chunk = raw.read1(4096, decode_content=True)
            except Exception:
                if guard:
                    guard.check()
                raise
            if guard:
                guard.check()
            if not chunk:
                return
            yield chunk
    else:
        yield from response.iter_content(chunk_size=4096)


def catalog():
    from core.downstream import list_downstream_keys
    blocked = model_guard.blocked_scopes()
    result = []
    sources = {}
    for d in list_downstream_keys():
        members = []
        seen = set()
        for r in d.get("routes", []):
            for model in r.get("models", []):
                source_id = (str(r["vendor_id"]), str(r["key_id"]))
                if source_id not in sources:
                    sources[source_id] = (get_vendor(source_id[0]), get_key(*source_id))
                v, k = sources[source_id]
                if not v or not k or k.get("enabled") is False or v.get("archived") or k.get("archived"):
                    continue
                ident = (str(r["vendor_id"]), str(r["key_id"]), model)
                if ident in seen or model_guard.scope(ident[0], model) in blocked or model not in get_enabled_models(k):
                    continue
                seen.add(ident)
                protocols = [p for p in effective_model_endpoints(v, k, model) if p in PROTOCOLS or MEDIA_PROTOCOLS.get(p) in d.get('endpoint_types', [])]
                if protocols:
                    members.append(dict(vendor_id=ident[0], key_id=ident[1], model=model, vendor_name=v.get("name", ""), key_name=k.get("name", ""), protocols=protocols))
        result.append(dict(id=d["id"], name=d["name"], members=members, daily_budget=d.get('daily_budget', {})))
    return result


_ATTEMPT_TOKEN_FIELDS = {
    'openai_chat': {'prompt_tokens': 'input_tokens', 'completion_tokens': 'output_tokens',
                    'total_tokens': 'total_tokens', 'prompt_tokens_details.cached_tokens': 'cache_read_tokens',
                    'completion_tokens_details.reasoning_tokens': 'reasoning_tokens'},
    'openai_responses': {'input_tokens': 'input_tokens', 'output_tokens': 'output_tokens',
                         'total_tokens': 'total_tokens', 'input_tokens_details.cached_tokens': 'cache_read_tokens',
                         'output_tokens_details.reasoning_tokens': 'reasoning_tokens'},
    'anthropic_messages': {'input_tokens': 'input_tokens', 'output_tokens': 'output_tokens',
                           'cache_read_input_tokens': 'cache_read_tokens', 'cache_creation_input_tokens': 'cache_write_tokens'},
    'gemini_generate': {'promptTokenCount': 'input_tokens', 'candidatesTokenCount': 'output_tokens',
                        'totalTokenCount': 'total_tokens', 'cachedContentTokenCount': 'cache_read_tokens',
                        'thoughtsTokenCount': 'reasoning_tokens'},
}


def _observe_attempt_usage(counts, obj, protocol):
    """Merge reported snapshots, never add cumulative SSE counters or retain arbitrary metadata."""
    kind = obj.get('type')
    if protocol == 'anthropic_messages' and kind == 'message_start':
        obj = obj.get('message')
    elif protocol == 'openai_responses' and isinstance(obj.get('response'), dict):
        obj = obj['response']
    if not isinstance(obj, dict):
        return
    usage = obj.get('usageMetadata' if protocol == 'gemini_generate' else 'usage')
    if not isinstance(usage, dict):
        return
    for path, name in _ATTEMPT_TOKEN_FIELDS[protocol].items():
        value = usage
        for key in path.split('.'):
            value = value.get(key) if isinstance(value, dict) else None
        if type(value) is int and 0 <= value < 2**53:
            counts[name] = value


def _attempt_cost(model, counts):
    """Estimate only the reported native input/output counters at local USD / 1M rates."""
    from core.pricing import get_model_price

    def unknown(reason):
        return {'estimated_usd': None, 'source': None, 'missing_reason': reason}

    if not {'input_tokens', 'output_tokens'} <= counts.keys():
        return unknown('incomplete_usage' if counts else 'missing_usage')
    try:
        price = get_model_price(model)
        if not price['known']:
            return unknown('unknown_price')
        rates = (price['input'], price['output'])
        if not all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in rates):
            return unknown('invalid_price')
        usd = (counts['input_tokens'] * rates[0] + counts['output_tokens'] * rates[1]) / 1_000_000
        if not math.isfinite(usd):
            return unknown('invalid_price')
        return {'estimated_usd': round(usd, 8), 'source': 'local_rate_table', 'missing_reason': None,
                'input_usd_per_million': rates[0], 'output_usd_per_million': rates[1]}
    except Exception:
        # A diagnostic lookup failure cannot change a provider result or cause replay.
        return unknown('price_unavailable')


class StreamScan:
    """Inspect SSE frames without changing their bytes or buffering the full answer."""
    def __init__(self, *, observe_usage=None):
        self.buffer = b""
        self.done = False
        self.complete_frame = False
        self.error = False
        self.usage = {}
        self.has_output = False
        self.observe_usage = observe_usage

    def feed(self, chunk):
        self.buffer += chunk
        if len(self.buffer) > 2 * 1024 * 1024:
            raise ValueError("SSE frame exceeds limit")
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            line = line.strip()
            if not line and self.done:
                self.complete_frame = True
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                self.done = True
                continue
            try:
                obj = json.loads(data)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(obj, dict):
                continue
            if self.observe_usage is not None:
                self.observe_usage(obj)
            kind = obj.get("type")
            for candidate in obj.get("candidates", []) if isinstance(obj.get("candidates"), list) else []:
                if not isinstance(candidate, dict):
                    continue
                self.has_output |= bool((candidate.get("content") or {}).get("parts"))
                self.done |= bool(candidate.get("finishReason"))
                self.error |= candidate.get("finishReason") not in (None, "STOP", "MAX_TOKENS")
            if obj.get("usageMetadata"):
                self.usage.update(usage_tokens(obj, "gemini_generate"))
            for choice in obj.get("choices", []) if isinstance(obj.get("choices"), list) else []:
                delta = choice.get("delta", {}) if isinstance(choice, dict) else {}
                if isinstance(delta, dict):
                    self.has_output |= bool(delta.get("content") or delta.get("tool_calls") or delta.get("function_call")
                                            or delta.get("reasoning_content") or delta.get("refusal") or delta.get("audio"))
            delta = obj.get("delta")
            self.has_output |= kind in ("response.output_text.delta", "response.function_call_arguments.delta", "response.reasoning_text.delta", "response.refusal.delta") and bool(delta)
            if kind == "content_block_delta" and isinstance(delta, dict):
                self.has_output |= bool(delta.get("text") or delta.get("partial_json") or delta.get("thinking"))
            block = obj.get("content_block")
            if kind == "content_block_start" and isinstance(block, dict):
                self.has_output |= block.get("type") in ('tool_use', 'tool_result') or bool(block.get("text") or block.get("thinking"))
            item = obj.get("item")
            if kind == "response.output_item.added" and isinstance(item, dict):
                self.has_output |= item.get("type") in ('function_call', 'function_call_output')
            self.done |= kind in ("message_stop", "response.completed", "response.incomplete")
            self.error |= bool(obj.get("error")) or kind in ("error", "response.failed")
            message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            response = obj.get("response") if isinstance(obj.get("response"), dict) else {}
            usage = obj.get("usage") or message.get("usage") or response.get("usage")
            if isinstance(usage, dict):
                self.usage.update(usage)


_TOOL_FAMILIES = {'opencode': 'OpenCode', 'codex_cli_rs': 'Codex CLI', 'claude-cli': 'Claude Code',
                  'curl': 'curl', 'openai/python': 'OpenAI Python SDK', 'openai/js': 'OpenAI JS SDK'}


def client_tool_family(user_agent):
    """Classify an advisory product prefix only. Never return arbitrary header data."""
    product = (user_agent or '')[:128].lower().strip()
    return next((label for prefix, label in _TOOL_FAMILIES.items()
                 if product == prefix or product.startswith((prefix + '/', prefix + ' '))), None)


def dispatch(downstream, body, protocol, session, send, usage_callback, *, client_source='unknown', client_tool=None):
    """Return a Flask response; once the first upstream bytes are yielded, never retry."""
    from flask import Response, jsonify
    from core.gateway_transport import GatewayCancelled
    if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not body["model"].strip():
        return jsonify(error={"message": "model is required", "type": "invalid_request_error"}), 400
    model = body["model"].strip()
    if "stream" in body and not isinstance(body["stream"], bool):
        return jsonify(error={"message": "stream must be a boolean", "type": "invalid_request_error"}), 400
    requested = model
    alias = None
    if client_source == 'public_api':
        from core.gateway_alias import match
        alias = match(downstream, model, protocol)
        if alias:
            if any(g['downstream_id'] == str(downstream['id']) and exposed_model(g) == model for g in groups()):
                alias = None
            else:
                model = alias['target']
    group, members = candidates(downstream, model, protocol)
    if alias and (group or {}).get('id') != alias['group_id']:
        group, members = None, []
    mask = None
    privacy = (group or {}).get('mask_contacts', False)
    if privacy is not False:
        try:
            from core.gateway_privacy import Mask
            if privacy is not True or protocol != 'openai_chat':
                raise ValueError
            mask = Mask()
            body = mask.request(body)
        except Exception:
            return jsonify(error={'type': 'privacy_blocked', 'message': 'Contact masking requires plain text Chat messages'}), 400
    plugin = None
    if group and members and protocol == 'openai_chat':
        try:
            from core import gateway_plugins
            body, plugin = gateway_plugins.apply(group, body)
        except Exception:
            return jsonify(error={'type': 'plugin_unavailable', 'message': 'Check local plugin binding'}), 503
    requirements = request_requirements(body)
    if members and (requirements["features"] or set(requirements["inputs"]) - {"text"}):
        eligible = []
        for member in members:
            capability = model_capability_record(member.get("vendor"), member.get("key"), member["model"])
            match = request_capability_match(capability, **requirements)
            if match["matches"]:
                eligible.append(member)
        members = eligible
    members, sticky_key = order_members(group, members, str(downstream["id"]), session[:256])
    compression = None
    if members and (group or {}).get('compress_tool_results') is True:
        from core.tool_compression import compact_request
        body, compression = compact_request(body, protocol)
    prepared = []
    conversion_error = None
    for member in members:
        for endpoint in member["upstream_protocols"]:
            try:
                payload = convert_request(body, protocol, endpoint, member["model"])
            except (UnsupportedConversion, KeyError, TypeError, ValueError) as exc:
                conversion_error = str(exc) if isinstance(exc, UnsupportedConversion) else "Invalid request for protocol conversion"
                continue
            prepared.append(dict(member, payload=payload, upstream_protocol=endpoint))
            break
    members = prepared
    started = time.monotonic()
    decision = None
    remaining_usd = None
    if members and group and group['strategy'] == 'intent':
        from decimal import Decimal
        from core.gateway_policy import rank_intent
        try:
            cap = budget.policy({'usd': group.get('intent_usd')})['usd']
            if protocol != 'openai_chat':
                raise ValueError
        except ValueError:
            return jsonify(error={'type':'invalid_intent_policy'}), 400
        remaining_usd = int(Decimal(str(cap)) * 1_000_000)
        members, decision = rank_intent(members, body)
        decision.update(cap_usd=cap, reserved_micro_usd=0)
    if members and group and group['strategy'] in ('low_latency', 'low_cost', 'quality', 'weighted'):
        from core.gateway_latency import rank_latency
        turn = gateway_state.next_turn((group['strategy'], group['id'], body.get('stream') is True))
        try:
            history = traces() if group['strategy'] in ('low_latency', 'low_cost') else []
        except Exception:
            log.warning('Gateway history unavailable; using cold-start order')
            history = []
        rank = rank_latency if group['strategy'] == 'low_latency' else rank_policy
        members, decision = rank(group, members, body.get('stream') is True, history, turn)
    deadline = started + (group or {}).get("timeout_seconds", 60)
    max_attempts = (group or {}).get("max_attempts", 3)
    trace = dict(id=uuid.uuid4().hex, at=datetime.now(timezone.utc).isoformat(), downstream_id=str(downstream["id"]),
                 client_source=client_source if client_source in ('public_api', 'web_chat') else 'unknown',
                 client_tool=client_tool if client_source == 'public_api' and client_tool in _TOOL_FAMILIES.values() else None,
                 group_id=(group or {}).get('id'), group_name=(group or {}).get('name'),
                 stream=body.get('stream') is True,
                 requested_model=requested, protocol=protocol, strategy=(group or {}).get("strategy", "priority"), attempts=[], status="running")
    if alias:
        trace['alias_revision'] = alias['revision']
    if mask:
        trace['masked_contacts'] = len(mask.values)
    if plugin:
        trace['plugin'] = plugin
    if decision:
        trace['selection'] = decision
    if compression is not None:
        trace['tool_compression'] = compression
    finalized = False
    live = _LiveRequest(trace, started)

    def finish(status):
        nonlocal finalized
        if finalized:
            return
        finalized = True
        live.close()
        trace["status"] = status
        trace["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        for attempt in trace['attempts']:
            if 'usage' in attempt:
                attempt['cost'] = _attempt_cost(attempt['model'], attempt['usage'])
        if 'actual_model' in trace:
            trace['estimated_cost'] = trace['attempts'][-1]['cost']['estimated_usd']
        try:
            record_trace(trace)
        except Exception:
            # A diagnostics storage failure must never cause a successful call to replay.
            log.error("Could not persist gateway trace %s", trace["id"])

    def fail(status, reason, code):
        trace['error_class'] = code
        finish('cancelled' if code == 'cancelled' else 'timeout' if status == 504 else 'failed')
        response = jsonify(error={"message": reason, "type": "gateway_error", "request_id": trace["id"]})
        response.status_code = status
        response.headers["X-Request-ID"] = trace["id"]
        return response

    if not members:
        if conversion_error:
            return fail(400, conversion_error, 'unsupported_conversion')
        return fail(404, "No eligible route for this model and protocol", 'no_eligible_route')
    attempts = 0
    last_status = 503
    limits = budget.scopes(downstream, group)
    advisor_sent = False
    if group and group['strategy'] == 'ai_advisor':
        from core.gateway_advisor import suggest
        sticky_key = ('advisor', group['id'], str(downstream['id']), hashlib.sha256(session[:256].encode()).hexdigest()) if session else None
        bound = gateway_state.binding(sticky_key) if sticky_key else None
        if bound and bound not in cooldowns() and any(identity(m) == bound for m in members):
            members = sorted(members, key=lambda m: identity(m) != bound)
            trace['advisor'] = dict(reason='advisor_sticky', sent=False)
        else:
            members, detail = suggest(group, members, requirements, body, deadline, send, limits, usage_callback)
            trace['advisor'] = detail
            if detail['reason'] == 'cancelled':
                return fail(499, 'Client disconnected', 'cancelled')
            advisor_sent = detail['sent']
            if advisor_sent:
                # The decision call is a network boundary. Never use a stale grant, key or capability.
                from core.downstream import get_downstream_key
                current = get_downstream_key(downstream['id'], include_secret=True)
                latest, eligible = candidates(current, model, protocol) if current else (None, [])
                if latest != group or budget.scopes(current, latest) != limits or (downstream.get('api_key') and current.get('api_key') != downstream['api_key']):
                    return fail(409, 'Gateway configuration changed during routing', 'advisor_changed')
                by_id = {identity(m): m for m in eligible}
                refreshed = []
                for prior in members:
                    fresh = by_id.get(identity(prior))
                    if not fresh or prior['upstream_protocol'] not in fresh['upstream_protocols']:
                        continue
                    if (requirements['features'] or set(requirements['inputs']) - {'text'}) and not request_capability_match(model_capability_record(fresh['vendor'],fresh['key'],fresh['model']), **requirements)['matches']:
                        continue
                    refreshed.append(dict(prior, **fresh))
                members = refreshed
                if not members:
                    return fail(404, 'No eligible route after decision', 'no_eligible_route')
                max_attempts -= 1
    denied = None
    intent_denied = None
    context_floor = None
    for member_index, member in enumerate(members):
        if context_floor is not None and (_context_limit(member) or 0) <= context_floor:
            trace["attempts"].append({k: member[k] for k in ("vendor_id", "key_id", "model")} | dict(status="context_ineligible"))
            continue
        locks = cooldowns()
        if identity(member) in locks:
            trace["attempts"].append({k: member[k] for k in ("vendor_id", "key_id", "model")} | dict(status="cooldown", cooldown_until=locks[identity(member)]["until"]))
            continue
        if attempts >= max_attempts or time.monotonic() >= deadline:
            break
        release = reserve((group['id'], identity(member)), member.get('max_concurrent', 0), deadline) if group else lambda: None
        if release is None:
            trace['attempts'].append({k: member[k] for k in ('vendor_id', 'key_id', 'model')} | dict(status='member_busy'))
            continue
        inspector = model_guard.Inspector.member(member, 'gateway')
        try:
            inspector.check()
            need_price = remaining_usd is not None or any('usd' in cfg for cfg in limits.values())
            price = budget.quote(member, _context_limit(member)) if need_price else None
            if remaining_usd is not None and (price is None or price[0] > remaining_usd):
                release()
                intent_denied = 'intent_cost_unknown' if price is None else 'intent_cost_limit'
                trace['attempts'].append({k: member[k] for k in ('vendor_id','key_id','model')} | dict(status=intent_denied))
                continue
            settle = budget.admit(limits, attempts == 0 and not advisor_sent, price)
            if remaining_usd is not None:
                remaining_usd -= price[0]
                decision['reserved_micro_usd'] += price[0]
                intent_denied = None
        except model_guard.Blocked as exc:
            release()
            return fail(403, exc.code, exc.code)
        except budget.Denied as exc:
            release()
            denied = exc
            trace['attempts'].append({k: member[k] for k in ('vendor_id','key_id','model')} | dict(status=exc.code))
            if exc.code == 'request_budget':
                break
            continue
        except Exception:
            release()
            return fail(503, 'Budget check unavailable', 'budget_unavailable')
        stream_owns_slot = False
        denied = None
        attempts += 1
        attempt = {k: member[k] for k in ("vendor_id", "key_id", "model")}
        attempt.update(vendor_name=member["vendor"].get("name", ""), key_name=member["key"].get("name", ""))
        attempt["upstream_protocol"] = member["upstream_protocol"]
        trace["attempts"].append(attempt)
        tick = time.monotonic()
        response = None
        stream = body.get("stream") is True
        endpoint = member["upstream_protocol"]
        # Scope this dictionary to an actual send, not a skipped candidate.
        counts = attempt['usage'] = {}
        converted = endpoint != protocol
        upstream_stream = stream and not converted
        try:
            payload = dict(member["payload"])
            if converted:
                payload["stream"] = False
                payload.pop("stream_options", None)
            live.attempting(attempts, attempt, tick)
            response = send(member, payload, endpoint, deadline)
            attempt["http_status"] = response.status_code
            last_status = response.status_code
            if not 200 <= response.status_code < 300:
                error_body = _read_error_body(response, deadline)
                _observe_attempt_usage(counts, error_body, endpoint)
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                reason, retry, seconds = classify_upstream_error(response.status_code, error_body)
                if reason == "context_length":
                    context_floor = _context_limit(member)
                    retry = context_floor is not None and any(
                        (_context_limit(candidate) or 0) > context_floor
                        for candidate in members[member_index + 1:]
                    )
                attempt.update(status=reason, elapsed_ms=round((time.monotonic() - tick) * 1000))
                attempt["error_class"] = reason
                attempt["cooldown_until"] = cool(member, seconds, reason, response.headers.get("Retry-After"))
                response.close()
                if retry:
                    continue
                return fail(last_status, reason, reason)
            # Bounded chunks even for a non-chunked response with no Content-Length.
            chunks = iter(response_chunks(response))
            first = next((c for c in chunks if c), b"")
            if time.monotonic() >= deadline:
                raise TimeoutError()
            if not first:
                raise GatewayResponseError("empty_response")
            attempt["first_byte_ms"] = round((time.monotonic() - tick) * 1000)
            scan = StreamScan(observe_usage=(lambda obj: _observe_attempt_usage(counts, obj, endpoint))
                              if upstream_stream else None)
            preflight_timeout = False
            if upstream_stream:
                if "text/event-stream" not in response.headers.get("Content-Type", ""):
                    raise ValueError("Expected SSE")
                # Buffer framing/heartbeats until useful output, EOF, or 64 KiB.
                # Reads share the absolute transport deadline; there is no
                # separate timer pretending to interrupt a blocking next().
                prelude = [first]
                prelude_size = len(first)
                scan.feed(first)
                while not scan.has_output and not scan.error and not scan.done and prelude_size < 64 * 1024:
                    try:
                        if time.monotonic() >= deadline:
                            raise TimeoutError()
                        chunk = next(chunks)
                    except StopIteration:
                        raise GatewayResponseError("empty_stream")
                    except TimeoutError:
                        preflight_timeout = True
                        break
                    if chunk:
                        prelude_size += len(chunk)
                        prelude.append(chunk)
                        scan.feed(chunk)
                if scan.has_output:
                    attempt["first_output_ms"] = round((time.monotonic() - started) * 1000)
                if scan.error:
                    raise GatewayResponseError("stream_error")
                if not scan.has_output and scan.done:
                    raise GatewayResponseError("empty_stream")
                first = b"".join(prelude)
            else:
                content = bytearray(first)
                if len(content) > 16 * 1024 * 1024:
                    raise ValueError("Response budget exceeded")
                for chunk in chunks:
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    if len(content) + len(chunk) > 16 * 1024 * 1024:
                        raise ValueError("Response budget exceeded")
                    content.extend(chunk)
                obj = json.loads(content)
                if isinstance(obj, dict):
                    _observe_attempt_usage(counts, obj, endpoint)
                if not isinstance(obj, dict) or obj.get("error"):
                    raise ValueError("Invalid upstream response")
                inspector.inspect(obj)
                inspector.finish()
                shape = "choices" if endpoint == "openai_chat" else "output" if endpoint == "openai_responses" else "candidates" if endpoint == "gemini_generate" else "content"
                if not isinstance(obj.get(shape), list) or not obj[shape] or obj.get("status") == "failed":
                    raise ValueError("Empty or incomplete upstream response")
                scan.usage = usage_tokens(obj, endpoint) if endpoint == "gemini_generate" else obj.get("usage") or {}
                if not isinstance(scan.usage, dict):
                    scan.usage = {}
                if converted:
                    portable = decode_response(obj, endpoint)
                    obj = encode_response(portable, protocol, member["model"])
                    content = json.dumps(obj, ensure_ascii=False).encode()
                    scan.usage = portable["usage"]
                    if stream:
                        chunks = iter(response_events(obj, protocol))
                        first = next(chunks)
                        scan.feed(first)

            def completed(status, selected=member, a=attempt, tracker=scan):
                if finalized:
                    return
                if settle and status == 'success':
                    settle(counts)
                a.update(status=status, elapsed_ms=round((time.monotonic() - tick) * 1000))
                if status != 'success':
                    trace['error_class'] = a['error_class'] = 'stream_error' if tracker.error else status
                trace["actual_model"] = selected["model"]
                # Normalize only numeric usage fields, never arbitrary upstream objects.
                trace["usage"] = {k: v for k, v in tracker.usage.items() if k in ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens", "total_tokens") and isinstance(v, (int, float)) and not isinstance(v, bool)}
                if status == "success" and sticky_key:
                    try:
                        gateway_state.remember(sticky_key, identity(selected))
                    except Exception:
                        log.error('Could not persist session binding for request %s', trace['id'])
                try:
                    usage_callback(selected, trace["usage"], round((time.monotonic() - started) * 1000), status == "success")
                except Exception:
                    pass
                finish(status)

            headers = {"X-Request-ID": trace["id"], "Cache-Control": "no-store", "X-Accel-Buffering": "no"}
            if not stream:
                if mask:
                    try:
                        content = mask.restore(obj)
                    except Exception:
                        response.close()
                        attempt.update(status='privacy_error', error_class='privacy_error')
                        return fail(502, 'Contact restoration failed', 'privacy_error')
                response.close()
                completed("success")
                return Response(bytes(content), status=last_status, content_type="application/json", headers=headers)

            def frames(iterator=chunks, initial=first, tracker=scan):
                yield initial
                if preflight_timeout:
                    raise TimeoutError()
                while not tracker.complete_frame:
                    try:
                        chunk = next(iterator)
                    except StopIteration:
                        break
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    if chunk:
                        tracker.feed(chunk)
                        if tracker.has_output and "first_output_ms" not in attempt:
                            attempt["first_output_ms"] = round((time.monotonic() - started) * 1000)
                        yield chunk

            def generate(upstream=response, tracker=scan):
                state = "interrupted"
                try:
                    output = mask.events(frames()) if mask else frames()
                    yield from inspector.events(output) if upstream_stream else output
                    state = "success" if tracker.done and tracker.has_output and not tracker.error else "truncated"
                    if state == "truncated":
                        yield b'\n\nevent: error\ndata: {"error":{"type":"gateway_stream_error","message":"Upstream stream ended without completion"}}\n\n'
                except GeneratorExit:
                    state = "cancelled"
                    raise
                except GatewayCancelled:
                    state = "cancelled"
                except model_guard.Blocked as exc:
                    state = exc.code
                    yield b'\n\nevent: error\ndata: ' + json.dumps({'error': {'type': state, 'message': 'Model output blocked'}}).encode() + b'\n\n'
                except TimeoutError:
                    state = "timeout"
                    yield b'\n\nevent: error\ndata: {"error":{"type":"gateway_timeout","message":"Request deadline exceeded"}}\n\n'
                except Exception:
                    # No replay after any bytes have been emitted.
                    yield b'\n\nevent: error\ndata: {"error":{"type":"gateway_stream_error","message":"Upstream stream interrupted"}}\n\n'
                finally:
                    try:
                        upstream.close()
                    finally:
                        release()
                    if state in ("interrupted", "truncated"):
                        cool(member, 15, state)
                    completed(state)
            result = Response(generate(), content_type="text/event-stream", headers=headers)
            @result.call_on_close
            def closed():
                try:
                    response.close()
                finally:
                    release()
                if not finalized:
                    completed("cancelled")
            stream_owns_slot = True
            return result
        except Exception as exc:
            if response is not None:
                response.close()
            if isinstance(exc, model_guard.Blocked):
                attempt.update(status=exc.code, error_class=exc.code, elapsed_ms=round((time.monotonic() - tick) * 1000))
                return fail(403, exc.code, exc.code)
            if isinstance(exc, GatewayCancelled):
                attempt.update(status="cancelled", elapsed_ms=round((time.monotonic() - tick) * 1000))
                attempt['error_class'] = 'cancelled'
                return fail(499, "Client disconnected", 'cancelled')
            reason = (exc.reason if isinstance(exc, GatewayResponseError) else
                      "timeout" if isinstance(exc, TimeoutError) or "Timeout" in type(exc).__name__ else
                      "invalid_response" if isinstance(exc, ValueError) else "transport_or_response_error")
            attempt.update(status=reason, error_class=reason, elapsed_ms=round((time.monotonic() - tick) * 1000), cooldown_until=cool(member, 15, reason))
            last_status = 504 if reason == "timeout" else 502
        finally:
            if not stream_owns_slot:
                release()
    if time.monotonic() >= deadline:
        return fail(504, "Request deadline exceeded", 'timeout')
    if denied:
        trace['budget_scope'], trace['budget_reset_at'] = denied.scope, denied.reset
        status = 422 if denied.code == 'budget_cost_unknown' else 429
        r = fail(status, f'{denied.code} ({denied.scope}); UTC daily window resets at {denied.reset}', denied.code)
        r.headers['X-Budget-Reset'] = str(denied.reset)
        if status == 429:
            r.headers['Retry-After'] = str(max(1, math.ceil(denied.reset-time.time())))
        return r
    if intent_denied:
        return fail(422, intent_denied, intent_denied)
    return fail(last_status if last_status >= 400 else 502, "Available routes exhausted or request deadline reached", 'routes_exhausted')

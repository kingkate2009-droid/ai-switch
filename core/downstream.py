"""Downstream keys & model routing.

A downstream key is a virtual API key that aggregates healthy upstream
vendor keys. Clients call AI Switch OpenAI/Anthropic-compatible endpoints
with the downstream secret; requests are routed to matching upstream
provider/key/model entries.

Routes auto-rebuild after health checks when auto_update=true:
- remove unhealthy / disabled upstreams
- add healthy upstreams whose models intersect selected_models
  (empty selected_models = all models from healthy keys)
"""
from __future__ import annotations

import logging
import secrets
import threading
from datetime import datetime, timezone
from typing import Any, Optional

from core.data import (
    _load_data,
    _next_id,
    _save_data,
    get_enabled_models,
    get_key,
    get_vendor,
    get_vendors,
    list_model_ids,
)
from core.endpoints import (
    DOWNSTREAM_ENDPOINT_TYPES,
    ENDPOINT_TO_DOWNSTREAM,
    EXTENSION_BUCKETS,
    expand_endpoint_values,
    model_modality,
)

log = logging.getLogger(__name__)
_lock = threading.Lock()

ENDPOINT_TYPES = DOWNSTREAM_ENDPOINT_TYPES


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _gen_secret() -> str:
    return "sk-aiswitch-" + secrets.token_urlsafe(32)


def _norm_models(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace(";", ",").split(",")]
        raw = parts
    if not isinstance(raw, (list, tuple)):
        return []
    out, seen = [], set()
    for m in raw:
        s = str(m or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s[:200])
    return out[:500]


def _norm_endpoint_types(raw) -> list[str]:
    if raw is None:
        return ["openai"]
    if isinstance(raw, str):
        raw = [p.strip() for p in raw.replace(";", ",").split(",")]
    if not isinstance(raw, (list, tuple)):
        return ["openai"]
    out = []
    for t in raw:
        s = str(t or "").lower().strip()
        s = EXTENSION_BUCKETS.get(s,s)
        if s in ("openai_chat", "openai-compatible", "openai_responses", "responses", "gemini", "gemini_generate"):
            s = "openai"
        if s in ("claude", "anthropic_messages", "messages"):
            s = "anthropic"
        if s in ("openai_images", "images", "dalle", "image_gen"):
            s = "image"
        if s in ("openai_videos", "videos", "video_gen"):
            s = "video"
        if s in ("openai_audio", "tts", "stt", "speech", "whisper"):
            s = "audio"
        if s in ("openai_translations", "translations", "translate"):
            s = "translation"
        if s in ENDPOINT_TYPES and s not in out:
            out.append(s)
    return out or ["openai"]


def _coarse_endpoint_types_for_model(vendor: dict, key: dict, model_id: str) -> list[str]:
    """Derive downstream buckets from verified matrix, else vendor/modality heuristics."""
    try:
        from core.endpoints import effective_model_endpoints, model_is_verified_usable
        if vendor.get('endpoint_type') in EXTENSION_BUCKETS:
            return [EXTENSION_BUCKETS[ep] for ep in effective_model_endpoints(vendor,key,model_id) if ep in EXTENSION_BUCKETS]
        if model_is_verified_usable(key, model_id):
            fine = effective_model_endpoints(vendor, key, model_id)
            buckets = []
            seen = set()
            for ep in fine:
                b = ENDPOINT_TO_DOWNSTREAM.get(ep) or ""
                if b and b not in seen:
                    seen.add(b)
                    buckets.append(b)
            if buckets:
                return buckets
    except Exception:
        pass
    mod = model_modality(model_id)
    if mod in ("image", "video", "audio", "translation"):
        return [mod]
    ep = (vendor.get("endpoint_type") or "openai").lower().strip()
    if ep in ("anthropic", "claude"):
        return ["anthropic"]
    if ep in ("google", "gemini"):
        return ["openai"]
    return ["openai"]


def list_downstream_keys(*, include_secret: bool = False) -> list[dict]:
    data = _load_data()
    items = list(data.get("downstream_keys") or [])
    if include_secret:
        return items
    out = []
    for it in items:
        d = dict(it)
        sec = d.get("api_key") or ""
        d["api_key_preview"] = (sec[:12] + "…" + sec[-4:]) if len(sec) > 18 else (sec[:8] + "…")
        d.pop("api_key", None)
        out.append(d)
    return out


def get_downstream_key(key_id: str, *, include_secret: bool = False) -> Optional[dict]:
    kid = str(key_id or "")
    for it in (_load_data().get("downstream_keys") or []):
        if str(it.get("id")) == kid:
            d = dict(it)
            if not include_secret:
                sec = d.get("api_key") or ""
                d["api_key_preview"] = (sec[:12] + "…" + sec[-4:]) if len(sec) > 18 else (sec[:8] + "…")
                d.pop("api_key", None)
            return d
    return None


def find_downstream_by_secret(api_key: str) -> Optional[dict]:
    secret = (api_key or "").strip()
    if secret.lower().startswith("bearer "):
        secret = secret[7:].strip()
    if not secret:
        return None
    for it in (_load_data().get("downstream_keys") or []):
        if it.get("enabled") is False:
            continue
        if (it.get("api_key") or "") == secret:
            return dict(it)
    return None


def _norm_model_prices(raw) -> dict:
    """Normalize {model: price} to a clean dict of positive floats."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        m = str(k or "").strip()
        if not m:
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f > 0:
            out[m[:200]] = round(f, 6)
    return out


def create_downstream_key(
    name: str,
    *,
    endpoint_types=None,
    selected_models=None,
    auto_update: bool = True,
    notes: str = "",
    enabled: bool = True,
    model_prices=None,
    daily_budget=None,
) -> dict:
    from core.gateway_budget import policy
    daily = policy({} if daily_budget is None else daily_budget)
    with _lock:
        data = _load_data()
        items = data.setdefault("downstream_keys", [])
        entry = {
            "id": _next_id(items),
            "name": (name or "downstream").strip()[:80] or "downstream",
            "api_key": _gen_secret(),
            "enabled": bool(enabled),
            "endpoint_types": _norm_endpoint_types(endpoint_types),
            "selected_models": _norm_models(selected_models),
            "model_prices": _norm_model_prices(model_prices),
            "auto_update": bool(auto_update),
            "routes": [],
            "notes": str(notes or "")[:500],
            "created_at": _now(),
            "updated_at": _now(),
        }
        if daily:
            entry['daily_budget'] = daily
        items.append(entry)
        _save_data(data)
    # rebuild outside lock
    return rebuild_downstream_routes(entry["id"]) or entry


def update_downstream_key(key_id: str, **kwargs) -> Optional[dict]:
    from core.gateway_budget import policy
    daily = policy(kwargs['daily_budget']) if 'daily_budget' in kwargs else None
    with _lock:
        data = _load_data()
        items = data.get("downstream_keys") or []
        found = None
        for it in items:
            if str(it.get("id")) == str(key_id):
                found = it
                break
        if not found:
            return None
        if daily is not None:
            found['daily_budget'] = daily
        if kwargs.get("name") is not None:
            found["name"] = str(kwargs["name"]).strip()[:80] or found["name"]
        if "enabled" in kwargs and kwargs["enabled"] is not None:
            found["enabled"] = bool(kwargs["enabled"])
        if "auto_update" in kwargs and kwargs["auto_update"] is not None:
            found["auto_update"] = bool(kwargs["auto_update"])
        if "notes" in kwargs and kwargs["notes"] is not None:
            found["notes"] = str(kwargs.get("notes") or "")[:500]
        if "endpoint_types" in kwargs and kwargs["endpoint_types"] is not None:
            found["endpoint_types"] = _norm_endpoint_types(kwargs["endpoint_types"])
        if "selected_models" in kwargs and kwargs["selected_models"] is not None:
            found["selected_models"] = _norm_models(kwargs["selected_models"])
        if "model_prices" in kwargs and kwargs["model_prices"] is not None:
            found["model_prices"] = _norm_model_prices(kwargs["model_prices"])
        if kwargs.get("rotate_secret"):
            found["api_key"] = _gen_secret()
        found["updated_at"] = _now()
        _save_data(data)
        kid = found["id"]
    if kwargs.get("rebuild", True) is not False:
        return rebuild_downstream_routes(kid)
    return get_downstream_key(kid, include_secret=True)


def delete_downstream_key(key_id: str) -> bool:
    with _lock:
        data = _load_data()
        items = data.get("downstream_keys") or []
        new_items = [it for it in items if str(it.get("id")) != str(key_id)]
        if len(new_items) == len(items):
            return False
        data["downstream_keys"] = new_items
        _save_data(data)
        return True


def _upstream_candidates() -> list[dict]:
    """List healthy/enabled upstream key+model inventory for routing.

    Each candidate is scoped to one coarse endpoint_type bucket so media and
    chat routes do not collide when the same key holds mixed models.
    """
    try:
        from core.health_checker import get_all_health_status
        health = get_all_health_status() or {}
    except Exception:
        health = {}

    from core.data import get_settings
    monitoring = get_settings().get("health_check_enabled", True)
    # (vendor,key,endpoint_type) → candidate
    from core import model_guard
    blocked = model_guard.blocked_scopes()
    grouped: dict[tuple, dict] = {}
    for v in get_vendors():
        if v.get("enabled") is False or v.get("archived"):
            continue
        vid = str(v.get("id") or "")
        for k in v.get("keys") or []:
            if k.get("enabled") is False or k.get("archived"):
                continue
            if not k.get("api_key"):
                continue
            kid = str(k.get("id") or "")
            h = health.get(f"{vid}:{kid}") or {}
            # only route to known-healthy or not-yet-checked (treat unchecked as usable if enabled)
            if h.get("healthy") is False and not k.get("skip_health_monitoring") and monitoring:
                continue
            models = get_enabled_models(k)
            if not models and h.get("models"):
                models = [
                    (m if isinstance(m, str) else (m.get("id") or m.get("name") or ""))
                    for m in (h.get("models") or [])
                ]
                models = [m for m in models if m]
            if not models:
                continue
            for mid in models:
                if model_guard.scope(vid, mid) in blocked:
                    continue
                buckets = _coarse_endpoint_types_for_model(v, k, mid)
                for ep in buckets:
                    gkey = (vid, kid, ep)
                    rec = grouped.get(gkey)
                    if not rec:
                        rec = {
                            "vendor_id": vid,
                            "key_id": kid,
                            "vendor_name": v.get("name") or "",
                            "key_name": k.get("name") or "",
                            "provider": v.get("provider") or "",
                            "api_url": (v.get("proxy_target") or v.get("api_url") or "").rstrip("/"),
                            "endpoint_type": ep,
                            "models": [],
                            "_model_set": set(),
                            "healthy": h.get("healthy"),
                            "api_key": k.get("api_key"),
                        }
                        grouped[gkey] = rec
                    if mid not in rec["_model_set"]:
                        rec["_model_set"].add(mid)
                        rec["models"].append(mid)
    out = []
    for rec in grouped.values():
        rec.pop("_model_set", None)
        out.append(rec)
    return out


def available_models_catalog(endpoint: str = None) -> dict:
    """Models available from healthy/enabled upstreams (for multi-select UI).

    Optional ``endpoint`` filters by coarse type (openai/anthropic/image/…)
    or fine-grained id (openai_images, …).
    """
    want = set()
    if endpoint:
        for part in str(endpoint).replace(";", ",").split(","):
            s = part.strip().lower()
            if not s:
                continue
            # fine → coarse
            expanded = expand_endpoint_values(s)
            if expanded:
                for ep in expanded:
                    b = ENDPOINT_TO_DOWNSTREAM.get(ep)
                    if b:
                        want.add(b)
            if s in ENDPOINT_TYPES:
                want.add(s)
            # alias leftovers
            aliases = {
                "openai_chat": "openai", "chat": "openai",
                "images": "image", "videos": "video",
                "tts": "audio", "translations": "translation",
            }
            if s in aliases:
                want.add(aliases[s])

    by_model: dict[str, dict] = {}
    for c in _upstream_candidates():
        ep = c.get("endpoint_type") or "openai"
        if want and ep not in want:
            continue
        for mid in c.get("models") or []:
            rec = by_model.setdefault(mid, {
                "model": mid,
                "sources": [],
                "endpoint_types": set(),
                "modality": model_modality(mid),
            })
            rec["sources"].append({
                "vendor_id": c["vendor_id"],
                "key_id": c["key_id"],
                "vendor_name": c["vendor_name"],
                "key_name": c["key_name"],
                "provider": c["provider"],
                "healthy": c.get("healthy"),
                "endpoint_type": ep,
            })
            rec["endpoint_types"].add(ep)
    items = []
    from core.pricing import get_model_price
    for mid, rec in by_model.items():
        price = get_model_price(mid)
        # min = cheapest of input/output rate, max = most expensive
        rates = [r for r in (price.get("input"), price.get("output")) if isinstance(r, (int, float))]
        p_min = min(rates) if rates else 0.0
        p_max = max(rates) if rates else 0.0
        items.append({
            "model": mid,
            "source_count": len(rec["sources"]),
            "sources": rec["sources"],
            "endpoint_types": sorted(rec["endpoint_types"]),
            "modality": rec.get("modality") or model_modality(mid),
            "price": {
                "min": round(float(p_min), 6),
                "max": round(float(p_max), 6),
                "input": price.get("input"),
                "output": price.get("output"),
                "blended": price.get("blended"),
                "known": price.get("known"),
            },
        })
    items.sort(key=lambda x: (-x["source_count"], str(x["model"]).lower()))
    return {"count": len(items), "models": items, "endpoint_types": list(ENDPOINT_TYPES)}


def rebuild_downstream_routes(key_id: str) -> Optional[dict]:
    """Rebuild active routes for one downstream key from health + selected models."""
    with _lock:
        data = _load_data()
        found = None
        for it in (data.get("downstream_keys") or []):
            if str(it.get("id")) == str(key_id):
                found = it
                break
        if not found:
            return None
        selected = list(found.get("selected_models") or [])
        auto = found.get("auto_update") is not False
        # even if auto_update is false, still prune dead routes when rebuild is forced
        candidates = _upstream_candidates()
        # strip secrets for stored routes
        routes = []
        model_map = {}  # model -> first route index
        for c in candidates:
            models = list(c.get("models") or [])
            if selected:
                models = [m for m in models if m in selected]
            if not models:
                continue
            route = {
                "vendor_id": c["vendor_id"],
                "key_id": c["key_id"],
                "vendor_name": c["vendor_name"],
                "key_name": c["key_name"],
                "provider": c["provider"],
                "api_url": c["api_url"],
                "endpoint_type": c.get("endpoint_type") or "openai",
                "models": models,
                "healthy": c.get("healthy"),
            }
            routes.append(route)
            for m in models:
                model_map.setdefault(m, len(routes) - 1)

        if not auto:
            # keep only routes that still exist among candidates and still match selection
            # (manual mode: prune unhealthy, don't invent new sources beyond previous set)
            prev = {(r.get("vendor_id"), r.get("key_id")) for r in (found.get("routes") or [])}
            routes = [r for r in routes if (r.get("vendor_id"), r.get("key_id")) in prev]

        found["routes"] = routes
        found["route_model_count"] = len(model_map)
        found["route_source_count"] = len(routes)
        found["updated_at"] = _now()
        _save_data(data)
        out = dict(found)
    return out


def rebuild_all_downstream_routes() -> dict:
    """Rebuild every auto_update downstream key. Called after health checks."""
    ids = []
    data = _load_data()
    for it in (data.get("downstream_keys") or []):
        if it.get("auto_update") is False:
            continue
        ids.append(str(it.get("id")))
    rebuilt = 0
    for kid in ids:
        if rebuild_downstream_routes(kid):
            rebuilt += 1
    return {"rebuilt": rebuilt, "total": len(ids)}


def resolve_route(downstream: dict, model: str, *, endpoint_type: str = "openai") -> Optional[dict]:
    """Pick an upstream route for model + endpoint type. Returns live secret included."""
    from core import model_guard
    blocked = model_guard.blocked_scopes()
    model = (model or "").strip()
    if not model:
        return None
    ep = (endpoint_type or "openai").lower().strip()
    # Normalize fine-grained → coarse
    if ep in ENDPOINT_TO_DOWNSTREAM:
        ep = ENDPOINT_TO_DOWNSTREAM[ep]
    aliases = {
        "openai_chat": "openai", "chat": "openai", "responses": "openai",
        "openai_images": "image", "images": "image",
        "openai_videos": "video", "videos": "video",
        "openai_audio": "audio", "tts": "audio", "speech": "audio",
        "openai_translations": "translation", "translations": "translation",
        "claude": "anthropic",
    }
    ep = aliases.get(ep, ep)
    # Downstream key must allow this endpoint family
    allowed = set(_norm_endpoint_types(downstream.get("endpoint_types")))
    if ep not in allowed and ep in ENDPOINT_TYPES:
        return None
    routes = list(downstream.get("routes") or [])
    # prefer routes whose endpoint_type matches request protocol when possible
    ordered = sorted(
        routes,
        key=lambda r: (0 if (r.get("endpoint_type") or "openai") == ep else 1),
    )
    for r in ordered:
        route_ep = (r.get("endpoint_type") or "openai").lower().strip()
        if (route_ep in EXTENSION_BUCKETS.values() or ep in EXTENSION_BUCKETS.values()) and ep != route_ep:
            continue
        # For media endpoints require exact bucket match; chat may fall back
        if ep in ("image", "video", "audio", "translation") and route_ep != ep:
            continue
        if ep == "anthropic" and route_ep not in ("anthropic",):
            continue
        models = r.get("models") or []
        if model not in models:
            # allow suffix match: provider/model vs model
            if not any(str(m) == model or str(m).endswith("/" + model) or model.endswith("/" + str(m)) for m in models):
                continue
        if any(model_guard.scope(r.get('vendor_id'), mid) in blocked for mid in [model, *models]
               if mid == model or str(mid).endswith('/' + model) or model.endswith('/' + str(mid))):
            continue
        # load live secret
        v = get_vendor(str(r.get("vendor_id")))
        k = get_key(str(r.get("vendor_id")), str(r.get("key_id"))) if v else None
        if not v or not k or not k.get("api_key") or k.get("enabled") is False:
            continue
        if v.get('endpoint_type') in EXTENSION_BUCKETS and EXTENSION_BUCKETS[v['endpoint_type']] != ep:
            continue
        return {
            "vendor": v,
            "key": k,
            "route": r,
            "api_url": (v.get("proxy_target") or v.get("api_url") or r.get("api_url") or "").rstrip("/"),
            "endpoint_type": route_ep or ep,
            "model": model,
        }
    return None


def list_models_for_downstream(downstream: dict) -> list[dict]:
    """Flatten models exposed by a downstream key.

    Includes the effective usage price: the per-model override when set, else
    the model's highest rate (default = max).
    """
    from core.pricing import get_model_price
    from core import model_guard
    blocked = model_guard.blocked_scopes()
    overrides = downstream.get("model_prices") or {}
    seen = set()
    out = []
    for r in downstream.get("routes") or []:
        for m in r.get("models") or []:
            if m in seen or model_guard.scope(r.get('vendor_id'), m) in blocked:
                continue
            seen.add(m)
            price = get_model_price(m)
            rates = [x for x in (price.get("input"), price.get("output")) if isinstance(x, (int, float))]
            p_min = min(rates) if rates else 0.0
            p_max = max(rates) if rates else 0.0
            override = overrides.get(m)
            usage = override if isinstance(override, (int, float)) and override > 0 else p_max
            out.append({
                "id": m,
                "object": "model",
                "owned_by": r.get("provider") or "ai-switch",
                "vendor_id": r.get("vendor_id"),
                "key_id": r.get("key_id"),
                "price_min": round(float(p_min), 6),
                "price_max": round(float(p_max), 6),
                "usage_price": round(float(usage), 6),
                "price_overridden": m in overrides,
            })
    out.sort(key=lambda x: str(x["id"]).lower())
    return out

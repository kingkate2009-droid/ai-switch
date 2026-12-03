import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

from backends.base import BackendAdapter, is_forced_key
from core.data import get_vendor, get_vendors, add_vendor, add_key, update_key, suggest_key_name

log = logging.getLogger(__name__)

def _openclaw_config_dir() -> Path:
    """~/.openclaw on all platforms (Windows: %USERPROFILE%\\.openclaw)."""
    env = (os.environ.get("OPENCLAW_HOME") or os.environ.get("OPENCLAW_CONFIG_DIR") or "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".openclaw"


OPENCLAW_CONFIG_DIR = _openclaw_config_dir()
OPENCLAW_CONFIG_PATH = OPENCLAW_CONFIG_DIR / "openclaw.json"
AGENT_DIR = OPENCLAW_CONFIG_DIR / "agents" / "main" / "agent"
AGENT_AUTH_PATH = AGENT_DIR / "auth-profiles.json"
AGENT_MODELS_PATH = AGENT_DIR / "models.json"
AGENT_SQLITE_PATH = AGENT_DIR / "openclaw-agent.sqlite"

MANAGER_VERSION = "2.0.5"
MIN_OPENCLAW_VERSION = "2026.3.0"
RECOMMENDED_OPENCLAW_VERSION = "2026.6.11"

# OpenClaw rejects certain model ids (e.g. xAI multi-agent). Filter at write boundary
# so health-scan inventory can still list them in the manager UI without breaking gateway.
_OPENCLAW_BLOCKED_MODEL_SUBSTR = (
    "multi-agent",
    "multi_agent",
)


def _is_blocked_openclaw_model(model_id: str, provider_id: str = "") -> bool:
    """Return True if this model must never be written into OpenClaw config."""
    mid = (model_id or "").strip().lower()
    if not mid:
        return True
    if any(s in mid for s in _OPENCLAW_BLOCKED_MODEL_SUBSTR):
        return True
    # refs like "xai/grok-4.20-multi-agent-0309"
    if "/" in mid:
        _, _, rest = mid.partition("/")
        if any(s in rest for s in _OPENCLAW_BLOCKED_MODEL_SUBSTR):
            return True
    pid = (provider_id or "").strip().lower()
    if pid in ("xai", "x-ai", "x_ai") and "multi-agent" in mid.replace("_", "-"):
        return True
    return False


def _filter_openclaw_model_list(models, provider_id: str = "") -> list:
    """Drop blocked models from [{id,name}|str] lists."""
    out = []
    seen = set()
    for m in models or []:
        mid = m["id"] if isinstance(m, dict) else m
        if not mid or mid in seen:
            continue
        if _is_blocked_openclaw_model(str(mid), provider_id):
            continue
        seen.add(mid)
        if isinstance(m, dict):
            out.append({"id": mid, "name": m.get("name") or mid})
        else:
            out.append({"id": mid, "name": mid})
    return out


def _sanitize_openclaw_defaults_models(defaults_models: dict) -> dict:
    """Remove blocked agents.defaults.models entries in-place and return dict."""
    if not isinstance(defaults_models, dict):
        return {}
    for ref in list(defaults_models.keys()):
        if _is_blocked_openclaw_model(str(ref)):
            del defaults_models[ref]
            continue
        # also block by model part after provider/
        if "/" in str(ref):
            prov, _, mid = str(ref).partition("/")
            if _is_blocked_openclaw_model(mid, prov):
                del defaults_models[ref]
    return defaults_models


def _sanitize_openclaw_providers(providers: dict) -> dict:
    """Strip blocked models from models.providers entries (in-place)."""
    if not isinstance(providers, dict):
        return {}
    for ocp_key, entry in list(providers.items()):
        if not isinstance(entry, dict):
            continue
        provider_id = ocp_key.split("@")[0] if "@" in ocp_key else ocp_key
        models = entry.get("models")
        if isinstance(models, list):
            filtered = _filter_openclaw_model_list(models, provider_id)
            if filtered:
                entry["models"] = filtered
            else:
                # keep a placeholder so OpenClaw custom providers still validate
                if any(_is_blocked_openclaw_model(
                    (m["id"] if isinstance(m, dict) else m) or "", provider_id
                ) for m in (models or [])):
                    # all models were blocked — use non-blocked default placeholder
                    entry["models"] = [{"id": "default", "name": "default"}]
                else:
                    entry["models"] = filtered
        elif isinstance(models, dict):
            # rare dict form
            new_m = {}
            for mid, mv in models.items():
                if _is_blocked_openclaw_model(str(mid), provider_id):
                    continue
                new_m[mid] = mv
            entry["models"] = new_m
    return providers


class OpenClawAdapter(BackendAdapter):
    name = "openclaw"
    display_name = "OpenClaw"

    @staticmethod
    def _ocp_url(base_url: str, endpoint_type: str = "") -> str:
        url = (base_url or "").rstrip("/")
        ep = (endpoint_type or "").lower()
        if not url:
            return url
        if "/api/proxy" in url:
            if not any(f"/v{n}" in url for n in (1, 2, 3, 4)):
                url += "/v1"
            return url
        version_paths = ("/v1", "/v2", "/v3", "/v4")
        if any(url.endswith(vp) or f"{vp}/" in url for vp in version_paths):
            return url
        # Anthropic-compatible product roots (…/anthropic) already point at the API root
        if ep == "anthropic" or url.rstrip("/").endswith("/anthropic") or "/anthropic/" in url + "/":
            if not url.endswith("/v1"):
                return url + "/v1"
            return url
        return url + "/v1"

    @staticmethod
    def _load_openclaw_config() -> dict:
        if not OPENCLAW_CONFIG_PATH.exists():
            return {}
        with open(OPENCLAW_CONFIG_PATH) as f:
            raw = f.read()
        # AI Switch writes this file with ``json.dump``, so the strict JSON
        # parser handles the common case in ~1ms. json5 is a pure-Python parser
        # that is roughly two orders of magnitude slower on the same document
        # and is only needed for hand-edited configs using json5 syntax.
        try:
            return json.loads(raw)
        except Exception:
            pass
        try:
            import json5
            return json5.loads(raw)
        except ImportError:
            return json.loads(raw)

    @staticmethod
    def _save_openclaw_config(cfg: dict) -> None:
        OPENCLAW_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmpf = tempfile.NamedTemporaryFile(mode="w", dir=str(OPENCLAW_CONFIG_DIR), delete=False, suffix=".json")
        try:
            json.dump(cfg, tmpf, indent=2, ensure_ascii=False)
            tmpf.close()
            shutil.move(tmpf.name, OPENCLAW_CONFIG_PATH)
        except Exception:
            os.unlink(tmpf.name)
            raise

    @staticmethod
    def _load_agent_auth() -> dict:
        if not AGENT_AUTH_PATH.exists():
            return {}
        with open(AGENT_AUTH_PATH) as f:
            return json.load(f)

    @staticmethod
    def _to_agent_profile(entry: dict, api_key: str) -> dict:
        """Convert our auth entry to the agent's expected format: {type, provider, key}."""
        return {
            "type": entry.get("mode", "api_key"),
            "provider": entry.get("provider", ""),
            "key": api_key or "",
        }

    @staticmethod
    def _build_agent_profiles(cfg: dict) -> dict:
        """Build agent profiles in {version:1, profiles: {key: {type, provider, key}}} format."""
        raw_profiles = cfg.get("auth", {}).get("profiles", {})
        providers = cfg.get("models", {}).get("providers", {})
        profiles = {}
        for ocp_key, profile in raw_profiles.items():
            pk_entry = providers.get(ocp_key, {})
            api_key = pk_entry.get("apiKey", "")
            profiles[ocp_key] = OpenClawAdapter._to_agent_profile(profile, api_key)
        return {"version": 1, "profiles": profiles}

    @staticmethod
    def _save_agent_auth(data: dict) -> None:
        AGENT_DIR.mkdir(parents=True, exist_ok=True)
        with open(AGENT_AUTH_PATH, "w") as f:
            json.dump(data, f, indent=2)

    @staticmethod
    def _load_agent_models() -> dict:
        if not AGENT_MODELS_PATH.exists():
            return {"providers": {}}
        with open(AGENT_MODELS_PATH) as f:
            return json.load(f)

    @staticmethod
    def _save_agent_models(data: dict) -> None:
        AGENT_DIR.mkdir(parents=True, exist_ok=True)
        with open(AGENT_MODELS_PATH, "w") as f:
            json.dump(data, f, indent=2)

    @staticmethod
    def _sync_auth_to_sqlite(wrapper: dict) -> bool:
        """Write auth profiles to agent SQLite. Returns True on success."""
        try:
            import time
            conn = sqlite3.connect(str(AGENT_SQLITE_PATH), timeout=5)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS auth_profile_store (
                    store_key TEXT NOT NULL PRIMARY KEY,
                    store_json TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                )
            """)
            conn.execute(
                "INSERT OR REPLACE INTO auth_profile_store (store_key, store_json, updated_at) VALUES (?, ?, ?)",
                ("primary", json.dumps(wrapper), int(time.time() * 1000)),
            )
            conn.commit()
            conn.close()
            return True
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower():
                log.warning("Agent SQLite locked, will rely on auth-profiles.json for next reload: %s", e)
            else:
                log.warning("SQLite write failed, agent will pick up auth-profiles.json on restart: %s", e)
            return False
        except Exception as e:
            log.error("Failed to sync auth profiles to SQLite: %s", e)
            return False

    def _save_auth_profiles(self, force_sync: bool = False) -> None:
        cfg = self._load_openclaw_config()
        wrapper = self._build_agent_profiles(cfg)

        # Write auth-profiles.json (agent reads this on restart)
        self._save_agent_auth(wrapper)

        # Write SQLite directly (so running agent picks it up immediately)
        sqlite_ok = self._sync_auth_to_sqlite(wrapper)

        # If SQLite write failed, restart gateway so agent re-reads auth-profiles.json
        if not sqlite_ok and force_sync:
            log.info("SQLite sync failed with force_sync=True, restarting gateway...")
            try:
                import subprocess
                subprocess.run(["openclaw", "gateway", "restart"], capture_output=True, timeout=10)
            except Exception as e:
                log.error("Gateway restart failed: %s", e)

    def on_key_added(self, vendor: dict, key: dict) -> None:
        self._sync_key_to_openclaw(vendor, key)

    def on_key_updated(self, vendor: dict, key: dict) -> None:
        if key.get("enabled", True):
            self._sync_key_to_openclaw(vendor, key)
        else:
            ocp_key = f"{vendor['provider']}@{key['name']}"
            self._remove_from_openclaw(ocp_key)
            old = f"{vendor['provider']}-{key['id']}"
            if old != ocp_key:
                self._remove_from_openclaw(old)
            # Remove from agents.defaults.models
            cfg = self._load_openclaw_config()
            defaults_models = cfg.get("agents", {}).get("defaults", {}).get("models", {})
            for model_ref in list(defaults_models.keys()):
                if model_ref.startswith(f"{vendor['provider']}/"):
                    del defaults_models[model_ref]
            self._save_openclaw_config(cfg)
            self._save_agent_models_config(get_vendors())

    def on_key_removed(self, vendor: dict, key: dict) -> None:
        ocp_key = f"{vendor['provider']}@{key['name']}"
        self._remove_from_openclaw(ocp_key)
        old = f"{vendor['provider']}-{key['id']}"
        if old != ocp_key:
            self._remove_from_openclaw(old)

    def on_vendor_removed(self, vendor: dict) -> None:
        for k in vendor.get("keys", []):
            ocp_key = f"{vendor['provider']}@{k['name']}"
            self._remove_from_openclaw(ocp_key)
            old = f"{vendor['provider']}-{k['id']}"
            if old != ocp_key:
                self._remove_from_openclaw(old)
        # Clean aggregate entry
        self._remove_from_openclaw(vendor["provider"])

    @staticmethod
    def _normalize_models(models, default_model: str = "",
                          disabled_models: Optional[list] = None,
                          provider_id: str = "", sync_models: Optional[list] = None) -> list[dict]:
        """Normalize model list to [{id, name}, ...]. Only enabled + OpenClaw-supported models.
        Empty result means: either no inventory yet, or all models disabled/blocked."""
        disabled = set(disabled_models or [])
        selected = set(sync_models) if isinstance(sync_models, list) else None
        out = []
        seen = set()
        has_inventory = False
        for m in models or []:
            mid = m["id"] if isinstance(m, dict) else m
            if not mid:
                continue
            has_inventory = True
            if mid in seen or mid in disabled or (selected is not None and mid not in selected):
                continue
            if _is_blocked_openclaw_model(str(mid), provider_id):
                continue
            seen.add(mid)
            out.append({"id": mid, "name": mid})
        if not out and default_model and default_model not in disabled and (
            selected is None or default_model in selected
        ):
            if not _is_blocked_openclaw_model(str(default_model), provider_id):
                out = [{"id": default_model, "name": default_model}]
        # If inventory exists but everything is disabled/blocked, stay empty (do not invent "default")
        if not out and has_inventory:
            return []
        return out

    def _sync_key_to_openclaw(self, vendor: dict, key: dict,
                               models_override: Optional[list] = None) -> None:
        if not key.get("api_key") or not key.get("enabled", True):
            return

        cfg = self._load_openclaw_config()
        provider_id = vendor["provider"]
        key_name = key["name"]
        ocp_key = f"{provider_id}@{key_name}"
        api_key = key["api_key"]
        api_url = vendor.get("proxy_target", "") or vendor.get("api_url", "")
        ep = vendor.get("endpoint_type", "openai") or "openai"
        ocp_url = self._ocp_url(api_url, ep) if api_url else ""
        api_type = self._get_api_type_for_vendor(vendor)
        raw_models = models_override if models_override is not None else key.get("models", [])
        forced = is_forced_key(str(vendor.get("id") or ""), str(key.get("id") or ""))
        skip_health = bool(key.get("skip_health_monitoring"))
        models = self._normalize_models(
            raw_models, key.get("default_model", ""),
            [] if (forced or skip_health) else (key.get("disabled_models") or []),
            sync_models=None if forced else key.get("sync_models"),
            provider_id=provider_id,
        )
        # Endpoint capability is model-scoped.  OpenClaw provider entries use
        # one API format, so keep only models that have a usable endpoint and
        # choose the dominant format for this key (reconcile handles mixed
        # formats by creating endpoint-specific entries). An explicit push
        # writes the whole scanned inventory instead.
        models = [m for m in models if self.selected_model_endpoint(vendor, key, m.get("id", ""))]
        model_formats = {
            m.get("id"): self._api_type_for_model(vendor, key, m.get("id", ""), force=forced)
            for m in models
        }

        # If all known models are disabled, remove from openclaw instead of inventing models
        if not models and (key.get("models") or key.get("disabled_models")):
            self._remove_from_openclaw(ocp_key)
            old = f"{vendor['provider']}-{key['id']}"
            if old != ocp_key:
                self._remove_from_openclaw(old)
            return

        # Keep previous models if scan returned empty (don't wipe working config)
        if not models:
            existing = cfg.get("models", {}).get("providers", {}).get(ocp_key, {})
            models = self._normalize_models(
                existing.get("models", []), key.get("default_model", ""),
                provider_id=provider_id, sync_models=key.get("sync_models"),
            )
            models = [m for m in models if self.selected_model_endpoint(vendor, key, m.get("id", ""))]
            # The fallback list may have come from an older config, so its
            # endpoint formats must be calculated again before grouping.
            model_formats = {
                m.get("id"): self._api_type_for_model(vendor, key, m.get("id", ""))
                for m in models
            }
        if not models:
            # A known inventory with no effective endpoint must not be
            # replaced by a fake model; otherwise backend sync would violate
            # the user's endpoint selection.  Only an entirely new key may
            # use the compatibility placeholder.
            if key.get("models") or key.get("disabled_models") or key.get("endpoint_capabilities"):
                self._remove_from_openclaw(ocp_key)
                return
            models = [{"id": "default", "name": "default"}]

        cfg.setdefault("models", {}).setdefault("providers", {})
        # One OpenClaw provider block has one API type.  Use endpoint-suffixed
        # blocks for mixed model capabilities so a Responses model is never
        # sent through Chat Completions (or vice versa).
        groups = {}
        for model in models:
            groups.setdefault(model_formats.get(model.get("id"), api_type), []).append(model)
        group_key_by_api = {}
        for group_api, group_models in groups.items():
            group_key = ocp_key if len(groups) == 1 else f"{ocp_key}@{group_api.replace('-', '_')}"
            group_key_by_api[group_api] = group_key
            cfg["models"]["providers"][group_key] = {
                "apiKey": api_key,
                "baseUrl": ocp_url,
                "api": group_api,
                "models": group_models,
            }
        if len(groups) > 1 and ocp_key in cfg["models"]["providers"]:
            del cfg["models"]["providers"][ocp_key]

        # Reconcile paths are authoritative and must remove stale suffix
        # entries when a later check collapses a mixed set to one endpoint.
        desired_group_keys = {
            ocp_key if len(groups) == 1 else f"{ocp_key}@{group_api.replace('-', '_')}"
            for group_api in groups
        }
        for stale_key in list(cfg["models"]["providers"]):
            if stale_key.startswith(ocp_key + "@") and stale_key not in desired_group_keys:
                del cfg["models"]["providers"][stale_key]
                cfg.setdefault("auth", {}).setdefault("profiles", {}).pop(stale_key, None)
                order = cfg.setdefault("auth", {}).setdefault("order", {}).get(provider_id, [])
                if isinstance(order, list) and stale_key in order:
                    order.remove(stale_key)

        group_keys = []
        for group_api in groups:
            group_key = ocp_key if len(groups) == 1 else f"{ocp_key}@{group_api.replace('-', '_')}"
            group_keys.append(group_key)
            cfg.setdefault("auth", {}).setdefault("profiles", {})[group_key] = {
                "provider": provider_id,
                "mode": "api_key",
            }
        order = cfg.setdefault("auth", {}).setdefault("order", {})
        if provider_id not in order:
            order[provider_id] = []
        for group_key in group_keys:
            if group_key not in order[provider_id]:
                order[provider_id].append(group_key)

        cfg.setdefault("agents", {}).setdefault("defaults", {}).setdefault("models", {})
        defaults_models = cfg["agents"]["defaults"]["models"]
        # Drop any previously synced blocked refs for this provider
        for ref in list(defaults_models.keys()):
            if ref.startswith(f"{provider_id}/") and _is_blocked_openclaw_model(ref, provider_id):
                del defaults_models[ref]
        for m in models:
            mid = m["id"]
            if _is_blocked_openclaw_model(mid, provider_id):
                continue
            group_api = model_formats.get(mid, api_type)
            group_key = group_key_by_api.get(group_api, ocp_key)
            defaults_models[f"{group_key}/{mid}"] = {}
        _sanitize_openclaw_defaults_models(defaults_models)

        self._rebuild_provider_aggregate(cfg, provider_id)
        _sanitize_openclaw_providers(cfg.get("models", {}).get("providers", {}))

        self._save_openclaw_config(cfg)
        self._save_auth_profiles(force_sync=True)
        self._save_agent_models_config(get_vendors())

    def _api_type_for_model(self, vendor: dict, key: dict, model_id: str,
                            force: bool = False) -> str:
        endpoint = self.selected_model_endpoint(vendor, key, model_id)
        if endpoint == "anthropic_messages":
            return "anthropic-messages"
        if endpoint == "gemini_generate":
            return "google-generative-ai"
        if endpoint == "openai_responses":
            return "openai-responses"
        return "openai-completions"

    def _get_api_type_for_vendor(self, vendor: dict) -> str:
        # Kept only for provider-level aggregate compatibility.  Concrete
        # model entries use _api_type_for_model(), never this vendor field.
        provider = str(vendor.get("provider") or "").lower()
        from core.endpoints import pinned_openai_endpoint
        if pinned := pinned_openai_endpoint(vendor):
            return 'openai-responses' if pinned == 'openai_responses' else 'openai-completions'
        if provider in ("anthropic", "claude"):
            return "anthropic-messages"
        if provider in ("google", "gemini"):
            return "google-generative-ai"
        return "openai-completions"

    def _get_api_type(self, provider_id: str) -> str:
        for v in get_vendors():
            if v["provider"] == provider_id:
                return self._get_api_type_for_vendor(v)
        return "openai-completions"

    def _rebuild_provider_aggregate(self, cfg: dict, provider_id: str) -> None:
        """Build models.providers.<provider> with apiKey (required by OpenClaw auth fallback)."""
        providers = cfg.get("models", {}).get("providers", {})
        entries = []
        agg = {"api": "", "models": {}, "baseUrl": "", "apiKey": ""}
        for ocp_key, entry in providers.items():
            if "@" not in ocp_key or ocp_key.split("@")[0] != provider_id:
                continue
            if not isinstance(entry, dict):
                continue
            if entry.get("api"):
                entries.append(entry)
            for m in entry.get("models", []):
                mid = m["id"] if isinstance(m, dict) else m
                if not mid or mid in agg["models"]:
                    continue
                if _is_blocked_openclaw_model(str(mid), provider_id):
                    continue
                agg["models"][mid] = {"id": mid, "name": mid}
            if not agg["baseUrl"] and entry.get("baseUrl"):
                agg["baseUrl"] = entry["baseUrl"]
            # Prefer first non-empty key for aggregate apiKey fallback
            if not agg["apiKey"] and entry.get("apiKey"):
                agg["apiKey"] = entry["apiKey"]
        formats = {entry.get("api") for entry in entries if entry.get("api")}
        if len(formats) > 1:
            # A provider aggregate has one API format, while the suffixed
            # entries above may intentionally contain Chat and Messages
            # models. Keeping a guessed aggregate would route one of those
            # models through the wrong API, so remove it entirely.
            providers.pop(provider_id, None)
            return
        agg["api"] = next(iter(formats), "")
        if agg["models"] and agg["api"]:
            providers[provider_id] = {
                "api": agg["api"],
                "baseUrl": agg["baseUrl"],
                "apiKey": agg["apiKey"],
                "models": list(agg["models"].values()),
            }
        elif provider_id in providers and "@" not in provider_id:
            # Drop empty aggregate
            del providers[provider_id]

    def _remove_from_openclaw(self, ocp_key: str) -> None:
        cfg = self._load_openclaw_config()
        changed = False

        models = cfg.get("models", {}).get("providers", {})
        model_keys = [ocp_key]
        if "@" in ocp_key:
            model_keys.extend(k for k in models if k.startswith(ocp_key + "@"))
        for model_key in model_keys:
            if model_key in models:
                del models[model_key]
                changed = True

        profiles = cfg.get("auth", {}).get("profiles", {})
        profile_keys = [ocp_key]
        if "@" in ocp_key:
            profile_keys.extend(k for k in profiles if k.startswith(ocp_key + "@"))
        for profile_key in profile_keys:
            if profile_key in profiles:
                del profiles[profile_key]
                changed = True

        order = cfg.get("auth", {}).get("order", {})
        for pname, pkey in list(order.items()):
            pk_list = pkey if isinstance(pkey, list) else [pkey]
            removed = [item for item in pk_list if item == ocp_key or (
                "@" in ocp_key and str(item).startswith(ocp_key + "@")
            )]
            if removed:
                pk_list[:] = [item for item in pk_list if item not in removed]
                if pk_list:
                    order[pname] = pk_list
                else:
                    del order[pname]
                changed = True
                break

        defaults_models = cfg.get("agents", {}).get("defaults", {}).get("models", {})
        provider_name = ocp_key.split("@")[0]
        ref_prefix = f"{ocp_key}/" if "@" in ocp_key else f"{provider_name}/"
        for model_ref in list(defaults_models.keys()):
            if model_ref.startswith(ref_prefix):
                del defaults_models[model_ref]
                changed = True

        if changed:
            provider_name = ocp_key.split("@")[0] if "@" in ocp_key else ocp_key
            self._rebuild_provider_aggregate(cfg, provider_name)
            self._save_openclaw_config(cfg)
            self._save_auth_profiles()
            self._save_agent_models_config(get_vendors())

    def reconcile(self) -> None:
        from core.gateway_sync import reconcile as reconcile_gateway
        if reconcile_gateway(self):
            return
        from core.data import get_backend_config
        if get_backend_config(self.name).get("disabled"):
            return

        cfg = self._load_openclaw_config()
        vendors = get_vendors()

        # Rebuild models.providers, auth.profiles, auth.order, agents.defaults.models
        new_models_provs = {}
        new_profiles = {}
        new_order = {}
        new_defaults = {}

        from core.health_checker import get_health_cache_snapshot, is_key_backend_syncable
        from backends.base import _health_max_age_hours

        health_cache = get_health_cache_snapshot()
        self._health_cache_snap = health_cache
        max_age = _health_max_age_hours()
        for v in vendors:
            pname = v["provider"]
            api_type = self._get_api_type_for_vendor(v)
            for k in v.get("keys", []):
                if not k.get("enabled", True) or not k.get("api_key"):
                    continue
                # Failed health checks must not remain in OpenClaw config, but an
                # explicit per-key sync skips the verdict entirely.
                if not is_key_backend_syncable(
                    v["id"], k, cache=health_cache, max_age_hours=max_age,
                    force=is_forced_key(str(v["id"]), str(k.get("id") or "")),
                ):
                    continue
                if not self.should_sync(v, k):
                    continue
                forced_key = is_forced_key(str(v.get("id") or ""), str(k.get("id") or ""))
                ignore_disabled = forced_key or bool(k.get("skip_health_monitoring"))
                models_list = self._normalize_models(
                    k.get("models", []), k.get("default_model", ""),
                    [] if ignore_disabled else (k.get("disabled_models") or []),
                    sync_models=None if forced_key else k.get("sync_models"),
                    provider_id=pname,
                )
                models_list = [m for m in models_list if self.selected_model_endpoint(v, k, m.get("id", ""))]
                # Skip keys whose models were all disabled (kept in system only)
                if not models_list and (k.get("models") or k.get("disabled_models")):
                    continue
                if not models_list:
                    if k.get("endpoint_capabilities"):
                        continue
                    models_list = [{"id": "default", "name": "default"}]

                base_ocp_key = f"{pname}@{k['name']}"
                api_key = k["api_key"]
                api_url = v.get("proxy_target", "") or v.get("api_url", "")
                ocp_url = self._ocp_url(api_url, v.get("endpoint_type", "")) if api_url else ""

                grouped = {}
                for model in models_list:
                    grouped.setdefault(
                        self._api_type_for_model(v, k, model.get("id", ""), force=forced_key), []
                    ).append(model)
                for group_api, group_models in grouped.items():
                    ocp_key = base_ocp_key if len(grouped) == 1 else f"{base_ocp_key}@{group_api.replace('-', '_')}"
                    new_models_provs[ocp_key] = {
                        "apiKey": api_key,
                        "baseUrl": ocp_url,
                        "api": group_api,
                        "models": group_models,
                    }
                    new_profiles[ocp_key] = {"provider": pname, "mode": "api_key"}
                    if pname not in new_order:
                        new_order[pname] = [ocp_key]
                    elif ocp_key not in new_order[pname]:
                        new_order[pname].append(ocp_key)

                for m in models_list:
                    mid = m["id"]
                    if _is_blocked_openclaw_model(mid, pname):
                        continue
                    group_api = self._api_type_for_model(v, k, mid, force=forced_key)
                    group_key = base_ocp_key if len(grouped) == 1 else f"{base_ocp_key}@{group_api.replace('-', '_')}"
                    new_defaults[f"{group_key}/{mid}"] = {}

        # Build provider-level aggregate entries (must include apiKey for OpenClaw fallback)
        provider_aggs = {}
        for ocp_key, entry in new_models_provs.items():
            if "@" not in ocp_key:
                continue
            pname = ocp_key.split("@")[0]
            if pname not in provider_aggs:
                api_type = self._get_api_type(pname)
                provider_aggs[pname] = {"api": api_type, "models": {}, "baseUrl": "", "apiKey": ""}
            for m in entry.get("models", []):
                mid = m["id"] if isinstance(m, dict) else m
                if not mid or _is_blocked_openclaw_model(str(mid), pname):
                    continue
                provider_aggs[pname]["models"][mid] = {"id": mid, "name": mid}
            if not provider_aggs[pname].get("baseUrl") and entry.get("baseUrl"):
                provider_aggs[pname]["baseUrl"] = entry["baseUrl"]
            if not provider_aggs[pname].get("apiKey") and entry.get("apiKey"):
                provider_aggs[pname]["apiKey"] = entry["apiKey"]
        # A provider-level aggregate is safe only when all model entries use
        # the same API format. Mixed Chat/Messages/Responses models must remain
        # endpoint-specific; otherwise OpenClaw routes them through one wrong
        # API and silently breaks only some models.
        for pname, agg in provider_aggs.items():
            entries = [
                entry for ocp_key, entry in new_models_provs.items()
                if "@" in ocp_key and ocp_key.split("@")[0] == pname
            ]
            formats = {entry.get("api") for entry in entries if entry.get("api")}
            if len(formats) > 1:
                continue
            agg["api"] = next(iter(formats), self._get_api_type(pname))
            new_models_provs[pname] = {
                "api": agg["api"],
                "baseUrl": agg["baseUrl"],
                "apiKey": agg["apiKey"],
                "models": list(agg["models"].values()),
            }

        _sanitize_openclaw_providers(new_models_provs)
        _sanitize_openclaw_defaults_models(new_defaults)
        cfg.setdefault("models", {})["providers"] = new_models_provs
        cfg.setdefault("auth", {})["profiles"] = new_profiles
        cfg.setdefault("auth", {})["order"] = new_order
        cfg.setdefault("agents", {}).setdefault("defaults", {})["models"] = new_defaults

        self._save_openclaw_config(cfg)
        self._save_auth_profiles(force_sync=True)
        self._save_agent_models_config(vendors)

    def _save_agent_models_config(self, vendors: list[dict]) -> None:
        """Write agent models.json with full provider entries (apiKey/baseUrl/api/models)."""
        mdata = {"providers": {}}
        active_providers = set()

        for v in vendors:
            pname = v["provider"]
            api_url = v.get("proxy_target", "") or v.get("api_url", "")
            ocp_url = self._ocp_url(api_url, v.get("endpoint_type", "")) if api_url else ""
            api_type = self._get_api_type_for_vendor(v)
            for k in v.get("keys", []):
                if not k.get("enabled", True) or not k.get("api_key"):
                    continue
                if not self.should_sync(v, k):
                    continue
                forced_key = is_forced_key(str(v.get("id") or ""), str(k.get("id") or ""))
                ignore_disabled = forced_key or bool(k.get("skip_health_monitoring"))
                models = self._normalize_models(
                    k.get("models", []), k.get("default_model", ""),
                    [] if ignore_disabled else (k.get("disabled_models") or []),
                    sync_models=None if forced_key else k.get("sync_models"),
                    provider_id=pname,
                )
                models = [m for m in models if self.selected_model_endpoint(v, k, m.get("id", ""))]
                if not models and (k.get("models") or k.get("disabled_models")):
                    continue
                if not models:
                    if k.get("endpoint_capabilities"):
                        continue
                    models = [{"id": "default", "name": "default"}]
                active_providers.add(pname)
                ocp_key = f"{pname}@{k['name']}"
                selected_formats = {}
                for model in models:
                    selected_formats.setdefault(
                        self._api_type_for_model(v, k, model.get("id", ""), force=forced_key), []
                    ).append(model)
                for group_api, group_models in selected_formats.items():
                    group_key = ocp_key if len(selected_formats) == 1 else f"{ocp_key}@{group_api.replace('-', '_')}"
                    mdata["providers"][group_key] = {
                        "apiKey": k["api_key"],
                        "baseUrl": ocp_url,
                        "api": group_api,
                        "models": group_models,
                    }

        # Aggregate per provider (with apiKey fallback)
        for pname in active_providers:
            agg_models = {}
            base_url = ""
            api_key = ""
            group_formats = set()
            for pk, pv in mdata["providers"].items():
                if "@" not in pk or pk.split("@")[0] != pname:
                    continue
                if pv.get("api"):
                    group_formats.add(pv.get("api"))
                for m in pv.get("models", []):
                    mid = m["id"] if isinstance(m, dict) else m
                    if not mid or mid in agg_models:
                        continue
                    if _is_blocked_openclaw_model(str(mid), pname):
                        continue
                    agg_models[mid] = {"id": mid, "name": mid}
                if not base_url and pv.get("baseUrl"):
                    base_url = pv["baseUrl"]
                if not api_key and pv.get("apiKey"):
                    api_key = pv["apiKey"]
            if agg_models and len(group_formats) <= 1:
                api_type = next(iter(group_formats), self._get_api_type(pname))
                mdata["providers"][pname] = {
                    "apiKey": api_key,
                    "baseUrl": base_url,
                    "api": api_type,
                    "models": list(agg_models.values()),
                }

        _sanitize_openclaw_providers(mdata.get("providers", {}))
        self._save_agent_models(mdata)

    def sync_from_backend(self) -> list[dict]:
        """Return import candidates only — does not write to system data.

        Actual import + dedup is handled by POST /api/sync.
        """
        cfg = self._load_openclaw_config()
        providers = cfg.get("models", {}).get("providers", {})
        profiles = cfg.get("auth", {}).get("profiles", {})
        # Group by provider → vendor candidate
        by_provider: dict = {}

        for ocp_key, entry in providers.items():
            if "@" not in ocp_key:
                continue
            provider, key_name = ocp_key.split("@", 1)
            profile = profiles.get(ocp_key, {}) if isinstance(profiles, dict) else {}
            api_key = entry.get("apiKey", profile.get("apiKey", ""))
            api_url = entry.get("baseUrl", profile.get("baseUrl", ""))
            if not api_key:
                continue

            provider_lower = provider.lower()
            if any(x in provider_lower for x in ("anthropic", "claude")):
                endpoint_type = "anthropic"
            elif any(x in provider_lower for x in ("google", "gemini")):
                endpoint_type = "google"
            elif any(x in provider_lower for x in ("deepseek",)):
                endpoint_type = "deepseek"
            else:
                endpoint_type = "openai"

            endpoint_type = {'openai-responses': 'openai_responses', 'openai-completions': 'openai_chat',
                             'anthropic-messages': 'anthropic', 'google-generative-ai': 'google'}.get(entry.get('api'), endpoint_type)
            bucket_id = (provider, endpoint_type, api_url)
            if bucket_id not in by_provider:
                by_provider[bucket_id] = {
                    "name": provider.replace("-", " ").title(),
                    "provider": provider,
                    "api_url": api_url or "",
                    "endpoint_type": endpoint_type,
                    "keys": [],
                    "_seen_secrets": set(),
                }
            bucket = by_provider[bucket_id]
            if not bucket.get("api_url") and api_url:
                bucket["api_url"] = api_url
            secret = str(api_key).strip()
            if secret in bucket["_seen_secrets"]:
                continue
            bucket["_seen_secrets"].add(secret)
            bucket["keys"].append({
                "name": key_name or f"from {self.name}",
                "api_key": api_key,
            })

        out = []
        for item in by_provider.values():
            item.pop("_seen_secrets", None)
            if item.get("keys"):
                out.append(item)
        return out

    def get_status(self) -> dict:
        from backends.base import (
            detect_install, status_from_detect, enriched_env,
            process_running, port_listening, INSTALL_CLI, INSTALL_APP,
        )

        # OpenClaw: primarily CLI + long-running gateway (daemon/service)
        det = detect_install(
            cli_commands=("openclaw", "openclaw.exe"),
            process_markers=(
                "openclaw/dist/index.js",
                "openclaw gateway",
                "openclaw.exe",
                "openclaw\\dist\\index.js",
            ),
            data_dirs=[OPENCLAW_CONFIG_DIR],
            config_files=[OPENCLAW_CONFIG_PATH],
            treat_config_as_installed=True,
        )
        version = det.get("version") or self.get_version()
        if version and "not found" not in version.lower() and "node.js" not in version.lower():
            det["version"] = version
            det["installed"] = True
            if INSTALL_CLI not in det.get("install_kinds", []):
                # version banner without PATH hit still means product present
                if det.get("install_kinds") == ["config"] or not det.get("install_kinds"):
                    det["install_kinds"] = list(dict.fromkeys(
                        [INSTALL_CLI] + list(det.get("install_kinds") or [])
                    ))

        env = enriched_env()
        port = None
        running = False
        message = ""
        try:
            r = subprocess.run(
                ["openclaw", "gateway", "status"],
                capture_output=True, text=True, timeout=10, env=env,
            )
            output = (r.stdout or "") + (r.stderr or "")
            low = output.lower()
            if re.search(r"runtime:\s*running", low) or re.search(r"\brunning\s*\(pid", low):
                running = True
            elif ("running" in low or "active" in low) and not any(
                x in low for x in ("not running", "stopped", "inactive", "is not running", "node.js v")
            ):
                running = True
            for line in output.split("\n"):
                if "port" in line.lower():
                    m = re.search(r"(\d{4,5})", line)
                    if m:
                        port = m.group(1)
            message = output.strip()[:200]
            if det.get("installed") and INSTALL_CLI not in (det.get("install_kinds") or []):
                det.setdefault("install_kinds", []).insert(0, INSTALL_CLI)
        except FileNotFoundError:
            if not det.get("installed"):
                return status_from_detect(
                    det,
                    not_installed_message="openclaw CLI not installed",
                    port=None,
                )
        except subprocess.TimeoutExpired:
            message = "Status check timed out"
        except Exception as e:
            message = str(e)[:200]

        if not running:
            if process_running(
                "openclaw/dist/index.js gateway",
                "openclaw gateway",
                "openclaw.exe",
                "openclaw\\dist\\index.js",
                "openclaw/dist/index.js",
            ):
                running = True
            elif port_listening(18789) or (port and port_listening(int(port))):
                running = True
                if INSTALL_APP not in (det.get("install_kinds") or []):
                    # gateway service without CLI on PATH
                    det.setdefault("install_kinds", []).append(INSTALL_APP)
        if not port and port_listening(18789):
            port = "18789"
        if not message:
            message = f"Gateway on :{port}" if running and port else ("Running" if running else "Stopped")
        det["installed"] = bool(det.get("installed") or running or OPENCLAW_CONFIG_PATH.exists())
        return status_from_detect(
            det,
            not_installed_message="openclaw CLI not installed",
            message=message[:200],
            running=running,
            port=port,
        )

    def restart(self) -> dict:
        from backends.base import enriched_env
        try:
            r = subprocess.run(
                ["openclaw", "gateway", "restart"],
                capture_output=True, text=True, timeout=15,
                env=enriched_env(),
            )
            time.sleep(2)
            output = r.stdout + r.stderr
            if r.returncode == 0:
                return {"success": True, "message": output.strip()[:200]}
            return {"success": False, "message": output.strip()[:200]}
        except FileNotFoundError:
            return {"success": False, "message": "openclaw CLI not found"}
        except subprocess.TimeoutExpired:
            return {"success": False, "message": "Restart timed out"}
        except Exception as e:
            return {"success": False, "message": str(e)[:200]}

    @property
    def config_files(self) -> list[dict]:
        return [
            {"path": str(OPENCLAW_CONFIG_PATH), "label": "Main Config", "type": "json"},
            {"path": str(AGENT_AUTH_PATH), "label": "Agent Auth Profiles", "type": "json"},
            {"path": str(AGENT_MODELS_PATH), "label": "Agent Models", "type": "json"},
        ]

    def get_version(self) -> str:
        from backends.base import enriched_env
        try:
            r = subprocess.run(
                ["openclaw", "--version"],
                capture_output=True, text=True, timeout=5,
                env=enriched_env(),
            )
            text = (r.stdout or "") + (r.stderr or "")
            for line in text.splitlines():
                s = line.strip()
                if not s:
                    continue
                if "node.js" in s.lower() and "required" in s.lower():
                    continue
                if s.lower().startswith("if you use nvm"):
                    continue
                return s[:80]
            return text.strip().split("\n")[0][:80] if text.strip() else "unknown"
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return "unknown"
        except Exception:
            return "unknown"

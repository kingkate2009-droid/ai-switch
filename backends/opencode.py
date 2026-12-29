import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import quote

import requests

from backends.base import BackendAdapter, home_config_dir, home_data_dir, is_forced_key, provider_label
from core.data import vendor_headers
from core.model_efforts import model_reasoning

log = logging.getLogger(__name__)

# Built-in provider IDs that OpenCode already knows (models.dev) — only need auth.json
_BUILTIN_PROVIDERS = {
    "openai", "anthropic", "google", "gemini", "deepseek", "openrouter",
    "groq", "xai", "mistral", "cohere", "together", "fireworks", "perplexity",
    "azure", "bedrock", "amazon-bedrock", "ollama", "deepinfra", "cerebras",
    "moonshot", "minimax", "nvidia", "huggingface", "vercel", "opencode",
    "github-copilot", "gitlab", "baseten", "helicone", "nebius", "venice",
    "zenmux", "zai", "zhipu",
}


class OpenCodeAdapter(BackendAdapter):
    """Sync vendors into OpenCode (auth.json + opencode.jsonc provider defs).

    OpenCode requires:
      1. data dir auth.json  →  { providerId: {type:"api", key:"..."} }
         macOS/Linux: ~/.local/share/opencode/auth.json
         Windows: %LOCALAPPDATA%\\opencode\\auth.json
      2. config dir opencode.jsonc for custom / proxy endpoints
         macOS/Linux: ~/.config/opencode/opencode.jsonc
         Windows: %APPDATA%\\opencode\\opencode.jsonc
    """

    name = "opencode"
    display_name = "OpenCode"
    MANAGED_TAG = "ai-switch"

    def __init__(self):
        self._last_runtime_apply = {
            "runtime_applied": False,
            "runtime_message": "New OpenCode sessions will use the updated config",
        }

    @property
    def _auth_path(self) -> Path:
        env = (os.environ.get("OPENCODE_DATA_DIR") or "").strip()
        if env:
            return Path(env).expanduser() / "auth.json"
        return home_data_dir("opencode") / "auth.json"

    @property
    def _config_dir(self) -> Path:
        env = (os.environ.get("OPENCODE_CONFIG_DIR") or "").strip()
        if env:
            return Path(env).expanduser()
        return home_config_dir("opencode")

    @property
    def _config_path(self) -> Path:
        """Always write to opencode.jsonc (OpenCode primary config)."""
        return self._config_dir / "opencode.jsonc"

    @property
    def _tui_config_path(self) -> Path:
        return self._config_dir / "tui.jsonc"

    def _config_candidates(self) -> list[Path]:
        d = self._config_dir
        return [
            d / "opencode.jsonc",
            d / "opencode.json",
            d / "opencode.jsonc.bak",
            d / "opencode.json.bak",
        ]

    # ── auth.json ──────────────────────────────────────────

    def _load_auth(self) -> dict:
        if self._auth_path.exists():
            try:
                with open(self._auth_path) as f:
                    return json.load(f)
            except Exception as e:
                log.warning("Failed to load opencode auth.json: %s", e)
        return {}

    def _save_auth(self, data: dict) -> None:
        self._auth_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="auth.", suffix=".tmp", dir=str(self._auth_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self._auth_path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    @staticmethod
    def _auth_entry(api_key: str) -> dict:
        return {"type": "api", "key": api_key}

    @staticmethod
    def _extract_key(val) -> str:
        if isinstance(val, dict):
            return val.get("key") or val.get("apiKey") or val.get("token") or ""
        if isinstance(val, str):
            return val
        return ""

    # ── opencode.jsonc ─────────────────────────────────────

    @staticmethod
    def _parse_jsonish(raw: str) -> dict:
        # First try pure JSON (our writes never use comments)
        cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", raw)
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            pass
        # jsonc: strip block comments + line comments NOT inside strings
        # Only treat // as comment when it starts a line (optional whitespace)
        no_block = re.sub(r"/\*.*?\*/", "", cleaned, flags=re.S)
        no_line = re.sub(r"(?m)^\s*//.*?$", "", no_block)
        return json.loads(no_line)

    def _load_config(self) -> dict:
        """Load best available config (prefer most providers)."""
        best = None
        best_n = -1
        for path in self._config_candidates():
            if not path.exists() or path.stat().st_size < 3:
                continue
            try:
                data = self._parse_jsonish(path.read_text(encoding="utf-8", errors="replace"))
            except Exception as e:
                log.debug("Skip unreadable %s: %s", path, e)
                continue
            if not isinstance(data, dict):
                continue
            n = len(data.get("provider") or {})
            if n > best_n:
                best = data
                best_n = n
        if best is None:
            return {"$schema": "https://opencode.ai/config.json", "provider": {}}
        best.setdefault("$schema", "https://opencode.ai/config.json")
        best.setdefault("provider", {})
        # Decode only exact mirrors of our managed legacy blocks. Rebuilding
        # the V2 view on save then handles wire changes and removed models;
        # independent/user-edited V2 entries remain untouched.
        native = best.get('providers') or {}
        for pid, block in best['provider'].items():
            if (isinstance(block, dict) and pid in native and
                    (block.get('options') or {}).get('_managed') == self.MANAGED_TAG and
                    block.get('npm') in self._V2_PACKAGES and
                    native[pid] == self.native_provider_block(block)):
                del native[pid]
        return best

    def _save_config(self, data: dict) -> None:
        path = self._config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        data.setdefault("$schema", "https://opencode.ai/config.json")
        data.setdefault("provider", {})
        # Never write managed options._managed into a key OpenCode might reject —
        # keep it under options for our tracking (OpenCode ignores unknown option keys)
        text = json.dumps(self._native_config(data), indent=2, ensure_ascii=False) + "\n"
        # Atomic write
        tmp = path.with_suffix(".jsonc.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
        # Keep plain .json in sync for tools that read it
        plain = self._config_dir / "opencode.json"
        try:
            plain_tmp = plain.with_suffix(".json.tmp")
            plain_tmp.write_text(text, encoding="utf-8")
            plain_tmp.replace(plain)
        except Exception:
            pass

    def _discover_server_urls(self) -> list[str]:
        """Find local OpenCode HTTP servers (configured URL + opencode listen ports)."""
        urls: list[str] = []
        seen = set()

        def _add(url: str) -> None:
            u = str(url or "").strip().rstrip("/")
            if not u or u in seen:
                return
            if not u.startswith("http://") and not u.startswith("https://"):
                u = "http://" + u
            seen.add(u)
            urls.append(u)

        configured = str(os.environ.get("OPENCODE_SERVER_URL") or "").strip()
        if configured:
            _add(configured)
        # Prefer fixed ports users are told to use
        for port in (4096, 4097, 4098, 4099):
            _add(f"http://127.0.0.1:{port}")

        # Only ports actually owned by an `opencode` process (avoid scanning unrelated listeners)
        try:
            out = subprocess.check_output(
                ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            for line in out.splitlines():
                if not line.lower().startswith("opencode"):
                    continue
                m = re.search(r"TCP\s+(\d+\.\d+\.\d+\.\d+|\[::1\]|localhost|\*|\[::\]):(\d+)\s+\(LISTEN\)", line)
                if not m:
                    continue
                host, port = m.group(1), m.group(2)
                if host in ("*", "0.0.0.0", "[::]", "::"):
                    host = "127.0.0.1"
                host = host.strip("[]")
                if host in ("::1",):
                    host = "127.0.0.1"
                _add(f"http://{host}:{port}")
        except Exception:
            pass
        return urls

    def _server_auth(self):
        username = str(os.environ.get("OPENCODE_SERVER_USERNAME") or "opencode")
        password = str(os.environ.get("OPENCODE_SERVER_PASSWORD") or "")
        return (username, password) if password else None

    def _apply_to_one_server(self, base_url: str, auth: dict, config: dict, basic_auth) -> dict:
        """Push auth+config to one server and force instance reload."""
        health = requests.get(f"{base_url}/global/health", auth=basic_auth, timeout=1.2)
        if health.status_code != 200:
            raise RuntimeError(f"health HTTP {health.status_code}")
        body = {}
        try:
            body = health.json() or {}
        except Exception:
            body = {}
        if body.get("healthy") is False:
            raise RuntimeError("server unhealthy")

        # Auth credentials (best-effort per provider)
        auth_ok = 0
        for provider_id, credentials in (auth or {}).items():
            try:
                response = requests.put(
                    f"{base_url}/auth/{quote(str(provider_id), safe='')}",
                    json=credentials,
                    auth=basic_auth,
                    timeout=3,
                )
                if response.status_code < 400:
                    auth_ok += 1
            except Exception:
                continue

        # Full config patch
        response = requests.patch(
            f"{base_url}/config",
            json=self._native_config(config),
            auth=basic_auth,
            timeout=8,
        )
        response.raise_for_status()

        # Force in-process reload so model lists refresh without new session
        disposed = False
        try:
            d = requests.post(f"{base_url}/instance/dispose", auth=basic_auth, timeout=3)
            disposed = d.status_code < 400
        except Exception:
            disposed = False

        # Give the server a beat to rebuild providers from the patched config
        if disposed:
            try:
                import time as _time
                _time.sleep(0.15)
            except Exception:
                pass

        # Refresh provider catalog endpoint (forces re-read after dispose)
        providers_n = 0
        models_n = 0
        try:
            prov = requests.get(f"{base_url}/config/providers", auth=basic_auth, timeout=4)
            if prov.status_code < 400:
                body = prov.json() or {}
                plist = body.get("providers") or []
                providers_n = len(plist)
                for p in plist:
                    m = p.get("models") if isinstance(p, dict) else None
                    if isinstance(m, dict):
                        models_n += len(m)
        except Exception:
            pass

        # Nudge TUI: toast + open model picker so the session UI rebuilds the list
        for path, payload in (
            ("/tui/show-toast", {
                "title": "AI Switch",
                "message": f"Models updated ({models_n} models) — picker refreshed",
                "variant": "success",
            }),
            ("/tui/open-models", {}),
        ):
            try:
                requests.post(f"{base_url}{path}", json=payload, auth=basic_auth, timeout=2)
            except Exception:
                pass

        verify = requests.get(f"{base_url}/config", auth=basic_auth, timeout=3)
        verify.raise_for_status()
        actual = verify.json() or {}
        expected_ids = set((config.get("provider") or {}).keys())
        actual_ids = set((actual.get("provider") or {}).keys())
        if expected_ids and not expected_ids.issubset(actual_ids):
            missing = sorted(expected_ids - actual_ids)[:5]
            log.debug("OpenCode runtime missing providers after patch: %s", missing)

        return {
            "url": base_url,
            "auth_ok": auth_ok,
            "disposed": disposed,
            "providers": providers_n,
            "models": models_n,
        }

    def _apply_running_server(self, auth: dict, config: dict) -> dict:
        """Hot-apply config to running OpenCode HTTP server(s).

        OpenCode TUI/server keeps providers in memory. Writing opencode.jsonc
        alone only affects *new* processes.  When a server is reachable we:
          1. PUT /auth/:id for each credential
          2. PATCH /config with the full managed config
          3. POST /instance/dispose to force reload without killing the TUI

        Start OpenCode with a fixed port for best results, e.g.::
            opencode --port 4096
        or set OPENCODE_SERVER_URL=http://127.0.0.1:4096
        """
        urls = self._discover_server_urls()
        basic_auth = self._server_auth()
        applied = []
        errors = []
        for base_url in urls:
            try:
                info = self._apply_to_one_server(base_url, auth, config, basic_auth)
                applied.append(info)
            except Exception as exc:
                err = str(exc)[:120]
                # Only keep errors for explicitly configured / healthy-looking URLs
                if base_url.rstrip("/") == str(os.environ.get("OPENCODE_SERVER_URL") or "").strip().rstrip("/") \
                        or ":4096" in base_url:
                    errors.append(f"{base_url}: {err}")
                continue

        if applied:
            urls_ok = ", ".join(a["url"] for a in applied)
            disposed_n = sum(1 for a in applied if a.get("disposed"))
            models_n = max((int(a.get("models") or 0) for a in applied), default=0)
            msg = f"Hot-reloaded OpenCode at {urls_ok}"
            if models_n:
                msg += f" · {models_n} models live"
            if disposed_n:
                msg += f" · instance reloaded ×{disposed_n}"
            msg += " · model picker opened (or press your model-switch key once)"
            return {"runtime_applied": True, "runtime_message": msg, "runtime_targets": applied}

        tui_running = False
        try:
            subprocess.check_output(["pgrep", "-x", "opencode"], stderr=subprocess.DEVNULL, timeout=1)
            tui_running = True
        except Exception:
            try:
                out = subprocess.check_output(["pgrep", "-fl", "opencode"], text=True, stderr=subprocess.DEVNULL, timeout=1)
                tui_running = bool(out.strip())
            except Exception:
                tui_running = False

        if tui_running:
            message = (
                "OpenCode is running but no HTTP server port was found. "
                "Config is on disk; in the TUI try opening the model picker again, "
                "or start with a fixed port: opencode --port 4096 "
                "(or set OPENCODE_SERVER_URL)."
            )
        else:
            message = "Config saved — start OpenCode to use the new models"
        if errors:
            message += f" ({errors[0]})"
        return {"runtime_applied": False, "runtime_message": message}

    def restart(self) -> dict:
        """Best-effort hot reload of running OpenCode servers (no process kill)."""
        auth = self._load_auth()
        cfg = self._load_config()
        result = self._apply_running_server(auth, cfg)
        self._last_runtime_apply = result
        return {
            "success": bool(result.get("runtime_applied")),
            "message": result.get("runtime_message") or "",
        }

    @staticmethod
    def _provider_id(vendor: dict) -> str:
        # Mirror the system vendor name. Using a generic protocol/provider id
        # such as "newapi" collapses unrelated vendors into one OpenCode slot.
        pid = (vendor.get("name") or vendor.get("provider") or "custom").strip()
        pid = re.sub(r"[^a-zA-Z0-9._-]+", "-", pid).strip("-").lower()
        return pid or "custom"

    @staticmethod
    def _legacy_provider_id(vendor: dict) -> str:
        pid = (vendor.get("provider") or vendor.get("name") or "custom").strip()
        pid = re.sub(r"[^a-zA-Z0-9._-]+", "-", pid).strip("-").lower()
        return pid or "custom"

    @staticmethod
    def _key_provider_id(vendor: dict, key: dict) -> str:
        """Unique provider id per vendor+key: ``<vendor_pid>-<key_slug>``.

        Lets a vendor with several healthy keys expose one OpenCode provider per
        key instead of collapsing them into a single best-key provider.
        """
        base = OpenCodeAdapter._provider_id(vendor)
        if OpenCodeAdapter._is_opencode_zen(vendor):
            base = "opencode"
        kname = (key.get("name") or key.get("id") or "key").strip()
        kslug = re.sub(r"[^a-zA-Z0-9._-]+", "-", kname).strip("-").lower() or "key"
        return f"{base}-{kslug}"

    @staticmethod
    def model_provider_id(key_pid: str, mid: str) -> str:
        # Separate pastes must coexist, even for IDs like lab/a and lab-a.
        slug = re.sub(r'[^a-z0-9._-]+', '-', mid.lower()).strip('-')[:48]
        suffix = hashlib.sha256(mid.encode()).hexdigest()[:10]
        return f'{key_pid}-model-{slug}-{suffix}' if slug else f'{key_pid}-model-{suffix}'

    @staticmethod
    def _npm_for_endpoint(endpoint_type: str) -> str:
        ep = (endpoint_type or "openai").lower()
        if ep == "anthropic":
            return "@ai-sdk/anthropic"
        if ep == "responses":
            return "@ai-sdk/openai"
        if ep in ("google", "gemini"):
            return "@ai-sdk/google"
        return "@ai-sdk/openai-compatible"

    _V2_PACKAGES = {'@ai-sdk/openai': 'openai-compatible/responses', '@ai-sdk/openai-compatible': 'openai-compatible',
                    '@ai-sdk/anthropic': 'anthropic-compatible', '@ai-sdk/google': 'google'}

    @classmethod
    def native_provider_block(cls, block: dict) -> dict:
        return {'name': block['name'], 'package': '@opencode/ai/providers/' + cls._V2_PACKAGES[block['npm']],
                'settings': {k: v for k, v in block['options'].items() if k != '_managed'},
                'models': {mid: dict(meta, modelID=mid) for mid, meta in block['models'].items()}}

    @staticmethod
    def _legacy_variants(npm: str, mid: str, efforts: list[str]) -> dict:
        """V1 merges these overrides with ProviderTransform.variants (v1.2.27)."""
        model = mid.lower()
        defaults = {'low', 'medium', 'high'}
        if npm == '@ai-sdk/anthropic':
            defaults = {'high', 'max'}
            if any(name in model for name in ('opus-4-6', 'opus-4.6', 'sonnet-4-6', 'sonnet-4.6')):
                defaults.update(('low', 'medium'))
            variants = {level: ({'thinking': {'type': 'disabled'}} if level == 'none' else
                                {'thinking': {'type': 'adaptive'}, 'effort': level}) for level in efforts}
        elif npm == '@ai-sdk/google':
            defaults = {'high', 'max'} if '2.5' in model else {'low', 'high'}
            if '3.1' in model:
                defaults.add('medium')
            variants = {level: {'thinkingConfig': (
                {'includeThoughts': False, 'thinkingBudget': 0} if level == 'none' else
                {'includeThoughts': True, 'thinkingLevel': level})} for level in efforts}
        else:
            if npm == '@ai-sdk/openai':
                if 'codex' in model:
                    if '5.2' in model or '5.3' in model:
                        defaults.add('xhigh')
                elif model == 'gpt-5' or 'gpt-5-' in model:
                    defaults.add('minimal')
            variants = {level: {'reasoningEffort': level} for level in efforts}
        # Omitting a default would leave it selectable on restricted relays.
        if any(token in model for token in ('deepseek', 'minimax', 'glm', 'mistral', 'kimi', 'k2p5')):
            defaults.clear()
        elif 'grok' in model:
            defaults = {'low', 'high'} if 'grok-3-mini' in model else set()
        elif npm == '@ai-sdk/openai' and model == 'gpt-5-pro':
            defaults.clear()
        for level in sorted(defaults.difference(efforts)):
            variants[level] = {'disabled': True}
        return variants

    @classmethod
    def legacy_provider_block(cls, block: dict) -> dict:
        """Export a user-owned V1 entry without changing the managed V2 source."""
        models = {}
        for mid, meta in block['models'].items():
            model = models[mid] = {'id': mid, 'name': meta['name']}
            reasoning = meta.get('capabilities', {}).get('reasoning')
            if reasoning:
                model['reasoning'] = reasoning['supported']
                if reasoning['supported']:
                    variants = cls._legacy_variants(block['npm'], mid, reasoning.get('effort', []))
                    if variants:
                        model['variants'] = variants
        return {'name': block['name'], 'npm': block['npm'],
                'options': {k: v for k, v in block['options'].items() if k != '_managed'},
                'models': models}

    def _native_config(self, config: dict) -> dict:
        # Keep the adapter's legacy provider view for compatibility. Mirror only
        # managed entries into V2, preserving any user-owned V2 provider IDs.
        native = dict(config.get('providers') or {})
        for pid, block in (config.get('provider') or {}).items():
            if (block.get('options') or {}).get('_managed') != self.MANAGED_TAG:
                continue
            if block.get('npm') not in self._V2_PACKAGES:
                continue
            if pid not in native:
                native[pid] = self.native_provider_block(block)
        return dict(config, providers=native) if native or 'providers' in config else config

    @staticmethod
    def _normalize_base_url(url: str, endpoint_type: str = "") -> str:
        url = (url or "").strip().rstrip("/")
        if not url:
            return url
        if re.search(r"/v\d+$", url):
            return url
        if any(x in url for x in ("/v1/", "/v2/", "/v3/", "/v4/")):
            return url
        if "/api/proxy" in url:
            return url if url.endswith("/v1") else url + "/v1"
        ep = (endpoint_type or "").lower()
        # Anthropic product roots (…/anthropic) need /v1 for AI SDK
        if ep == "anthropic" or url.endswith("/anthropic") or "/anthropic/" in url + "/":
            return url + "/v1"
        return url + "/v1"

    @staticmethod
    def _models_map(key: dict, include_all: bool = False, *, vendor=None) -> dict:
        """Model map for one provider block.

        ``include_all`` is used by an explicit per-key push: every fetched
        model is written, including ones a health check parked in
        ``disabled_models`` and ones excluded from ``sync_models``.
        """
        from core.data import get_enabled_models, list_model_ids, model_id_of
        out = {}
        inline = {model_id_of(m): m for m in key.get('models') or [] if isinstance(m, dict)}
        for mid in (list_model_ids(key) if include_all else get_enabled_models(key)):
            m = inline.get(mid, {})
            name = (key.get("model_aliases") or {}).get(mid) or m.get('name') or mid
            out[mid] = {"name": str(name)}
            # Keep the controls on the managed source block too, so the V2
            # mirror remains exactly reproducible across catalog revisions.
            if controls := model_reasoning(vendor or {}, key, mid, m):
                out[mid]['capabilities'] = {'reasoning': controls}
        return out

    @staticmethod
    def _is_opencode_zen(vendor: dict) -> bool:
        """OpenCode Zen / built-in opencode provider — models come from models.dev.

        Writing a managed provider.opencode.models map overrides the catalog and
        hides free models (big-pickle, *-free, etc.). Auth-only is correct.
        """
        raw = (vendor.get("provider") or vendor.get("name") or "").strip().lower()
        pid = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw).strip("-")
        api_url = (vendor.get("proxy_target") or vendor.get("api_url") or "").strip().lower()
        # Exact / common aliases
        if pid in ("opencode", "zen", "opencode-zen", "opencode-zen-free", "zen-free"):
            if not api_url or "opencode.ai" in api_url:
                return True
        # Name contains both tokens (e.g. "OpenCode Zen Free", "opencode-2")
        if ("opencode" in pid or "opencode" in raw) and (
            "zen" in pid or "zen" in raw or not api_url or "opencode.ai" in api_url
        ):
            if not api_url or "opencode.ai" in api_url:
                return True
        if "opencode.ai" in api_url and (
            "/zen" in api_url or "zen." in api_url or "/go" in api_url
        ):
            return True
        return False

    def _is_custom(self, vendor: dict) -> bool:
        # Zen must stay on built-in catalog (auth.json only)
        if self._is_opencode_zen(vendor):
            return False
        from core.endpoints import pinned_openai_endpoint
        if pinned_openai_endpoint(vendor):
            return True
        pid = self._provider_id(vendor)
        if pid not in _BUILTIN_PROVIDERS:
            return True
        api_url = (vendor.get("proxy_target") or vendor.get("api_url") or "").strip()
        if not api_url:
            return False
        defaults = {
            "openai": "api.openai.com",
            "anthropic": "api.anthropic.com",
            "deepseek": "api.deepseek.com",
            "openrouter": "openrouter.ai",
            "groq": "api.groq.com",
            "xai": "api.x.ai",
            "google": "generativelanguage.googleapis.com",
            "gemini": "generativelanguage.googleapis.com",
            "opencode": "opencode.ai",
            "zai": "api.z.ai",
            "zhipu": "open.bigmodel.cn",
        }
        host = defaults.get(pid, "")
        if host and host in api_url and not vendor.get("proxy_target"):
            return False
        return True

    @staticmethod
    def _provider_label(vendor: dict, key: dict, suffix: str = "") -> str:
        """Display label for a per-key provider: ``<vendor> · <key>``.

        Provider ids are per vendor+key, so the label must carry both halves;
        a bare key name ("key-kqww") or a bare vendor name made the OpenCode
        model picker ambiguous.
        """
        label = provider_label(vendor, key)
        if suffix:
            label = f"{label} ({suffix})"
        return label

    def _build_provider_block(self, vendor: dict, key: dict, existing: Optional[dict] = None) -> dict:
        """Build one OpenCode provider block.

        OpenCode selects one SDK implementation per provider block.  The
        public helper below splits a mixed key into several blocks; this
        method deliberately receives the already-filtered model map so a
        block can never contain models for another SDK.
        """
        api_url = vendor.get("proxy_target") or vendor.get("api_url") or ""
        ep = vendor.get("endpoint_type") or "openai"
        # Infer anthropic from URL when endpoint_type missing
        if (not ep or ep == "openai") and ("/anthropic" in (api_url or "").lower() or "api.anthropic.com" in (api_url or "").lower()):
            ep = "anthropic"
        base_url = self._normalize_base_url(api_url, ep)
        models = self._models_map(key, vendor=vendor)
        if not models and existing and not key.get('models'):
            models = dict(existing.get('models') or {})
        selected_endpoint = next(iter(models), "")
        if selected_endpoint:
            selected_endpoint = self.selected_model_endpoint(vendor, key, selected_endpoint)
        if selected_endpoint == "anthropic_messages":
            ep = "anthropic"
        elif selected_endpoint == "gemini_generate":
            ep = "google"
        elif selected_endpoint == "openai_responses":
            ep = "responses"
        else:
            ep = "openai"
        base_url = self._normalize_base_url(api_url, ep)
        block = {
            "npm": self._npm_for_endpoint(ep),
            "name": self._provider_label(vendor, key),
            "options": {
                "baseURL": base_url,
                "_managed": self.MANAGED_TAG,
            },
            "models": models,
        }
        if key.get("api_key"):
            block["options"]["apiKey"] = key["api_key"]
        self._apply_vendor_headers(block, vendor)
        # Prefer non-empty baseURL from existing if new empty
        if not base_url and existing:
            prev = (existing.get("options") or {}).get("baseURL")
            if prev:
                block["options"]["baseURL"] = prev
        return block

    @staticmethod
    def _apply_vendor_headers(block: dict, vendor: dict) -> None:
        """Attach a vendor's custom request headers to a provider block."""
        headers = vendor_headers(vendor)
        if headers:
            block.setdefault("options", {})["headers"] = headers

    @staticmethod
    def _endpoint_family(endpoint: str) -> str:
        if endpoint == "anthropic_messages":
            return "anthropic"
        if endpoint == "gemini_generate":
            return "google"
        if endpoint == "openai_chat":
            return "openai"
        if endpoint == "openai_responses":
            return "responses"
        return ""

    def _build_provider_blocks(self, vendor: dict, key: dict, base_pid: str,
                               existing: Optional[dict] = None) -> dict[str, dict]:
        """Return provider blocks grouped by the SDK endpoint family.

        A single OpenCode provider cannot mix ``@ai-sdk/openai-compatible``
        with ``@ai-sdk/anthropic`` or ``@ai-sdk/google``.  Grouping here keeps
        model-level endpoint selection intact while preserving one API key.
        Responses-only models use their own provider package.
        """
        forced = is_forced_key(str(vendor.get("id") or ""), str(key.get("id") or ""))
        raw = self._models_map(key, include_all=forced, vendor=vendor)
        usable = self.models_for_sync(vendor, key)
        groups: dict[str, dict] = {}
        for mid in usable:
            family = self._endpoint_family(self.selected_model_endpoint(vendor, key, mid))
            if family:
                groups.setdefault(family, {})[mid] = raw[mid]
        if not groups and existing:
            # Preserve a legacy block only when it still has no inventory
            # metadata to evaluate. A detected/manual empty endpoint set must
            # not be resurrected here.
            if not key.get("models") and not key.get("endpoint_capabilities"):
                family = self._endpoint_family(self.selected_model_endpoint(vendor, key, 'default'))
                if family:
                    groups[family] = dict(existing.get("models") or {})
        if not groups:
            return {}
        multiple = len(groups) > 1
        out = {}
        for family, models in groups.items():
            pid = base_pid if not multiple else f"{base_pid}-{family}"
            previous = existing if pid == base_pid else None
            out[pid] = self._build_provider_block_for_models(
                vendor, key, models, family, previous,
                suffix=family if multiple else "",
            )
        return out

    def _build_provider_block_for_models(self, vendor: dict, key: dict, models: dict,
                                         family: str, existing: Optional[dict] = None,
                                         suffix: str = "") -> dict:
        api_url = vendor.get("proxy_target") or vendor.get("api_url") or ""
        ep = family
        block = {
            "npm": self._npm_for_endpoint(ep),
            # One provider slot exists per vendor+key, so the label names both.
            "name": self._provider_label(vendor, key, suffix),
            "options": {"baseURL": self._normalize_base_url(api_url, ep), "_managed": self.MANAGED_TAG},
            "models": models,
        }
        if key.get("api_key"):
            block["options"]["apiKey"] = key["api_key"]
        self._apply_vendor_headers(block, vendor)
        if not block["options"]["baseURL"] and existing:
            prev = (existing.get("options") or {}).get("baseURL")
            if prev:
                block["options"]["baseURL"] = prev
        return block

    def _pick_best_key(self, vendor: dict, *, exclude: tuple[str, str] = None) -> Optional[dict]:
        """Return the unified primary → backup → first-healthy key."""
        selected = self.pick_syncable_key(vendor=vendor, exclude=exclude)
        return selected[1] if selected else None

    # ── lifecycle ──────────────────────────────────────────

    def on_key_added(self, vendor: dict, key: dict) -> None:
        if not key.get("api_key") or not key.get("enabled", True):
            return
        pid = self._provider_id(vendor)
        # Force official Zen onto built-in id so /models shows free catalog
        if self._is_opencode_zen(vendor):
            pid = "opencode"

        auth = self._load_auth()
        auth[pid] = self._auth_entry(key["api_key"])
        self._save_auth(auth)

        # Zen / pure built-ins: auth only — never write models map (hides free models)
        if self._is_opencode_zen(vendor) or (
            not self._is_custom(vendor) and not vendor.get("proxy_target")
        ):
            cfg = self._load_config()
            entry = (cfg.get("provider") or {}).get(pid)
            if entry and (entry.get("options") or {}).get("_managed") == self.MANAGED_TAG:
                del cfg["provider"][pid]
                self._save_config(cfg)
                log.info("OpenCode: cleared managed override for built-in '%s'", pid)
            else:
                log.info("OpenCode: auth for built-in '%s'", pid)
            return

        if self._is_custom(vendor) or key.get("models") or vendor.get("proxy_target"):
            cfg = self._load_config()
            cfg.setdefault("provider", {})
            existing = cfg["provider"].get(pid) or {}
            blocks = self._build_provider_blocks(vendor, key, pid, existing)
            desired_pids = set(blocks)
            for old_pid, old_entry in list(cfg["provider"].items()):
                if (old_pid == pid or old_pid.startswith(pid + "-")) and \
                        (old_entry.get("options") or {}).get("_managed") == self.MANAGED_TAG \
                        and old_pid not in desired_pids:
                    del cfg["provider"][old_pid]
            cfg["provider"].update(blocks)
            for auth_pid in list(auth):
                if (auth_pid == pid or auth_pid.startswith(pid + "-")) and auth_pid not in desired_pids:
                    del auth[auth_pid]
            for block_pid in desired_pids:
                auth[block_pid] = self._auth_entry(key["api_key"])
            self._save_auth(auth)
            self._save_config(cfg)
            log.info("OpenCode: provider '%s' + auth synced", pid)
        else:
            log.info("OpenCode: auth for built-in '%s'", pid)

    def on_key_updated(self, vendor: dict, key: dict) -> None:
        if key.get("enabled", True) and key.get("api_key"):
            self.on_key_added(vendor, key)
        else:
            self.on_key_removed(vendor, key)

    def _effective_provider_id(self, vendor: dict) -> str:
        if self._is_opencode_zen(vendor):
            return "opencode"
        return self._provider_id(vendor)

    def on_key_removed(self, vendor: dict, key: dict) -> None:
        pid = self._effective_provider_id(vendor)
        from core.data import get_vendors

        # Prefer another healthy key for the same effective provider id
        for v in get_vendors():
            if self._effective_provider_id(v) != pid:
                continue
            other = self._pick_best_key(
                v,
                exclude=(str(vendor.get("id") or ""), str(key.get("id") or "")),
            )
            if other and other.get("id") != key.get("id"):
                self.on_key_added(v, other)
                return

        auth = self._load_auth()
        # Also drop endpoint-split ids (for example provider-anthropic) and
        # the legacy id if Zen was stored under a non-opencode id.
        legacy = self._legacy_provider_id(vendor)
        drop_ids = {pid, legacy}
        auth_changed = False
        for auth_pid in list(auth):
            if any(auth_pid == drop or auth_pid.startswith(drop + "-") for drop in drop_ids):
                del auth[auth_pid]
                auth_changed = True
        if auth_changed:
            self._save_auth(auth)

        cfg = self._load_config()
        changed = False
        for drop_pid in {pid, legacy}:
            for config_pid, entry in list((cfg.get("provider") or {}).items()):
                if config_pid != drop_pid and not config_pid.startswith(drop_pid + "-"):
                    continue
                if entry and (entry.get("options") or {}).get("_managed") == self.MANAGED_TAG:
                    del cfg["provider"][config_pid]
                    changed = True
        if changed:
            self._save_config(cfg)
            log.info("OpenCode: removed managed provider '%s'", pid)

    @property
    def supports_active_switch(self) -> bool:
        return True

    def list_providers(self) -> list[dict]:
        """List OpenCode providers (system vendors + managed config entries)."""
        from core.data import get_enabled_models, get_vendors
        cfg = self._load_config()
        auth = self._load_auth()
        providers_cfg = cfg.get("provider") or {}
        # preferred default provider if present in config
        preferred = ""
        try:
            preferred = str((cfg.get("model") or "").split("/")[0] or "")
        except Exception:
            preferred = ""
        if not preferred:
            preferred = str((cfg.get("provider_id") or cfg.get("default_provider") or "") or "")

        out = []
        seen = set()
        for v in get_vendors():
            pid = self._effective_provider_id(v)
            k = self._pick_best_key(v)
            if not k or not self.should_sync(v, k):
                continue
            # Zen free catalog does not require key model inventory
            if not self._is_opencode_zen(v):
                if (k.get("models") or k.get("disabled_models")) and not self.models_for_sync(v, k):
                    continue
            if pid in seen:
                continue
            seen.add(pid)
            models = get_enabled_models(k) or []
            pcfg = providers_cfg.get(pid) or {}
            if not pcfg:
                split = [
                    (split_pid, split_cfg) for split_pid, split_cfg in providers_cfg.items()
                    if split_pid.startswith(pid + "-") and isinstance(split_cfg, dict)
                ]
                if split:
                    pcfg = split[0][1]
            opts = pcfg.get("options") or {}
            base = opts.get("baseURL") or opts.get("baseUrl") or (v.get("proxy_target") or v.get("api_url") or "")
            if self._is_opencode_zen(v):
                base = base or "https://opencode.ai/zen"
                preview = "Zen free catalog (models.dev)"
                model_list = list(models)[:20]
            else:
                preview = ", ".join(list(models)[:6]) + ("…" if len(models) > 6 else "")
                model_list = list(models)[:20]
            out.append({
                "id": pid,
                "name": v.get("name") or pcfg.get("name") or pid,
                "base_url": base,
                "vendor_id": str(v.get("id") or ""),
                "vendor_name": v.get("name") or "",
                "key_id": str(k.get("id") or ""),
                "key_name": k.get("name") or "",
                "models": model_list,
                "model_preview": preview,
                "active": bool(
                    preferred and (preferred == pid or preferred.startswith(pid + "-"))
                ) or (not preferred and (pid in auth or any(x.startswith(pid + "-") for x in auth))),
                "managed": True,
                "has_auth": pid in auth or any(x.startswith(pid + "-") for x in auth),
                "auth_only": self._is_opencode_zen(v),
            })

        # config-only managed providers not in system
        for pid, pcfg in providers_cfg.items():
            if pid in seen:
                continue
            opts = pcfg.get("options") or {}
            if opts.get("_managed") != self.MANAGED_TAG and pid not in auth:
                continue
            models = list((pcfg.get("models") or {}).keys())
            out.append({
                "id": pid,
                "name": pcfg.get("name") or pid,
                "base_url": opts.get("baseURL") or opts.get("baseUrl") or "",
                "vendor_id": "",
                "vendor_name": "",
                "models": models[:20],
                "model_preview": ", ".join(models[:6]) + ("…" if len(models) > 6 else ""),
                "active": bool(preferred and preferred == pid),
                "managed": opts.get("_managed") == self.MANAGED_TAG,
                "has_auth": pid in auth,
            })

        # if nothing marked active, mark first with auth
        if out and not any(x.get("active") for x in out):
            for x in out:
                if x.get("has_auth"):
                    x["active"] = True
                    break
        out.sort(key=lambda x: (0 if x.get("active") else 1, (x.get("name") or "").lower()))
        return out

    def get_active_provider(self) -> dict:
        for p in self.list_providers():
            if p.get("active"):
                return {
                    "active_provider": p.get("id") or "",
                    "name": p.get("name") or "",
                    "base_url": p.get("base_url") or "",
                }
        return {"active_provider": "", "name": "", "base_url": ""}

    def switch_provider(self, provider_id: str = "", vendor_id: str = "", key_id: str = "") -> dict:
        """Make a vendor/provider the preferred OpenCode slot (auth + managed provider + default model)."""
        from core.data import get_enabled_models, get_vendor, get_vendors

        vendor = None
        if vendor_id:
            vendor = get_vendor(vendor_id)
        if not vendor and provider_id:
            # match by provider id (including Zen → opencode)
            for v in get_vendors():
                if self._effective_provider_id(v) == provider_id or self._provider_id(v) == provider_id:
                    vendor = v
                    break
        if not vendor:
            return {"success": False, "message": "Vendor not found for OpenCode switch"}

        pid = self._effective_provider_id(vendor)
        key = None
        if key_id:
            for k in vendor.get("keys") or []:
                if (
                    str(k.get("id")) == str(key_id)
                    and k.get("api_key")
                    and self.should_sync(vendor, k)
                ):
                    key = k
                    break
        if not key:
            key = self._pick_best_key(vendor)
        if not key or not key.get("api_key"):
            return {"success": False, "message": "No enabled key on vendor"}
        if not self.is_installed():
            return {"success": False, "message": "OpenCode not installed"}

        # Auth always
        auth = self._load_auth()
        auth[pid] = self._auth_entry(key["api_key"])
        self._save_auth(auth)

        cfg = self._load_config()
        cfg.setdefault("provider", {})

        # Zen / pure built-ins: auth only — never write models map (hides free catalog)
        if self._is_opencode_zen(vendor) or (
            not self._is_custom(vendor) and not vendor.get("proxy_target")
        ):
            entry = cfg["provider"].get(pid)
            if entry and (entry.get("options") or {}).get("_managed") == self.MANAGED_TAG:
                del cfg["provider"][pid]
            # Prefer a free catalog model if none set; leave model empty so OpenCode picks
            models = get_enabled_models(key) or []
            if models and not self._is_opencode_zen(vendor):
                cfg["model"] = f"{pid}/{models[0]}"
            self._save_config(cfg)
            return {
                "success": True,
                "active_provider": pid,
                "message": f"OpenCode active → {vendor.get('name') or pid} (auth-only, free catalog)",
                "model": cfg.get("model") or "",
                "vendor_id": str(vendor.get("id") or ""),
                "key_id": str(key.get("id") or ""),
            }

        existing = cfg["provider"].get(pid) or {}
        blocks = {}
        if not existing or (existing.get("options") or {}).get("_managed") == self.MANAGED_TAG or self._is_custom(vendor):
            blocks = self._build_provider_blocks(vendor, key, pid, existing)
            for old_pid, old_entry in list(cfg["provider"].items()):
                if (old_pid == pid or old_pid.startswith(pid + "-")) and \
                        (old_entry.get("options") or {}).get("_managed") == self.MANAGED_TAG \
                        and old_pid not in blocks:
                    del cfg["provider"][old_pid]
            cfg["provider"].update(blocks)
            auth = self._load_auth()
            for auth_pid in list(auth):
                if (auth_pid == pid or auth_pid.startswith(pid + "-")) and auth_pid not in blocks:
                    del auth[auth_pid]
            for block_pid in blocks:
                auth[block_pid] = self._auth_entry(key["api_key"])
            self._save_auth(auth)

        models = get_enabled_models(key) or []
        if not models and key.get("default_model"):
            models = [str(key.get("default_model"))]
        if models:
            usable = [mid for mid in models if self.selected_model_endpoint(vendor, key, mid)]
            if usable:
                mid = usable[0]
                family = self._endpoint_family(self.selected_model_endpoint(vendor, key, mid))
                target_pid = pid if len(blocks) <= 1 else f"{pid}-{family}"
                cfg["model"] = f"{target_pid}/{mid}"
        self._save_config(cfg)

        return {
            "success": True,
            "active_provider": pid,
            "message": f"OpenCode active → {vendor.get('name') or pid}",
            "model": cfg.get("model") or "",
            "vendor_id": str(vendor.get("id") or ""),
            "key_id": str(key.get("id") or ""),
        }

    def reconcile(self) -> None:
        """Rebuild managed providers from the best active key per provider."""
        from core.gateway_sync import reconcile as reconcile_gateway
        if reconcile_gateway(self):
            return
        from core.data import get_backend_config, get_enabled_models, get_vendors
        from backends import _scope_key_ids, _scope_vendor_ids

        if get_backend_config(self.name).get("disabled"):
            return

        auth = self._load_auth()
        cfg = self._load_config()
        cfg.setdefault("provider", {})

        vendor_scope = _scope_vendor_ids()
        key_scope = _scope_key_ids()
        scoped = vendor_scope is not None or key_scope is not None
        scoped_pids = set()
        scoped_legacy_pids = set()
        if scoped:
            for scoped_vendor in get_vendors():
                vid = str(scoped_vendor.get("id") or "")
                if vendor_scope is not None and vid not in vendor_scope:
                    continue
                if key_scope is not None and not any(
                    f"{vid}:{str(k.get('id') or '')}" in key_scope
                    for k in scoped_vendor.get("keys") or []
                ):
                    continue
                # Add every key-suffixed provider id for this vendor plus the bare
                # vendor id, so a scoped push can clean up all its managed providers.
                keys = scoped_vendor.get("keys") or []
                pids = [self._key_provider_id(scoped_vendor, k) for k in keys] or [self._provider_id(scoped_vendor)]
                pids.append(self._provider_id(scoped_vendor))
                scoped_pids.update(pids)
                legacy_pid = self._legacy_provider_id(scoped_vendor)
                if legacy_pid not in pids:
                    scoped_legacy_pids.add(legacy_pid)

        # Group by provider id per KEY (not per vendor): a vendor with several
        # healthy keys exposes one OpenCode provider per key.
        desired: dict[str, tuple[dict, dict]] = {}
        auth_only_pids: set[str] = set()
        for v in get_vendors():
            for k in v.get("keys") or []:
                pid = self._key_provider_id(v, k)
                if not k.get("enabled", True) or not k.get("api_key"):
                    continue
                if not self.should_sync(v, k):
                    continue
                if not self._is_opencode_zen(v):
                    if (k.get("models") or k.get("disabled_models")) and not self.models_for_sync(v, k):
                        continue
                if pid not in desired:
                    desired[pid] = (v, k)
                if self._is_opencode_zen(v) or (
                    not self._is_custom(v) and not v.get("proxy_target")
                ):
                    auth_only_pids.add(pid)

        if scoped:
            new_auth = dict(auth)
            for auth_pid in list(new_auth):
                if any(
                    auth_pid == pid or auth_pid.startswith(pid + "-")
                    for pid in (scoped_pids | scoped_legacy_pids)
                ):
                    del new_auth[auth_pid]
        else:
            new_auth = {k: v for k, v in auth.items()
                        if isinstance(v, dict) and v.get("type") in ("oauth", "token")}

        desired_config_pids: set[str] = set()
        for pid, (v, k) in desired.items():
            if pid in auth_only_pids or self._is_opencode_zen(v):
                new_auth[pid] = self._auth_entry(k["api_key"])
                existing = cfg["provider"].get(pid) or {}
                if existing and (existing.get("options") or {}).get("_managed") == self.MANAGED_TAG:
                    del cfg["provider"][pid]
                continue
            if self._is_custom(v) or k.get("models") or v.get("proxy_target") or v.get("api_url"):
                existing = cfg["provider"].get(pid) or {}
                blocks = self._build_provider_blocks(v, k, pid, existing)
                desired_config_pids.update(blocks)
                for block_pid in blocks:
                    new_auth[block_pid] = self._auth_entry(k["api_key"])
                for old_pid, old_entry in list(cfg["provider"].items()):
                    if (old_pid == pid or old_pid.startswith(pid + "-")) and \
                            (old_entry.get("options") or {}).get("_managed") == self.MANAGED_TAG \
                            and old_pid not in blocks:
                        del cfg["provider"][old_pid]
                cfg["provider"].update(blocks)

        # Drop managed providers no longer desired
        for pid, entry in list(cfg.get("provider", {}).items()):
            scoped_targets = scoped_pids | scoped_legacy_pids
            if scoped and pid not in scoped_targets and not any(
                pid.startswith(target + "-") for target in scoped_targets
            ):
                continue
            if (entry.get("options") or {}).get("_managed") == self.MANAGED_TAG and \
                    pid not in desired and pid not in desired_config_pids:
                del cfg["provider"][pid]
            # Always drop managed override on auth-only pids (e.g. zen free models)
            if pid in auth_only_pids and (entry.get("options") or {}).get("_managed") == self.MANAGED_TAG:
                del cfg["provider"][pid]

        self._save_auth(new_auth)
        self._save_config(cfg)
        self._last_runtime_apply = self._apply_running_server(new_auth, cfg)
        log.info("OpenCode reconcile: %d provider(s), %d credential(s)",
                  len(cfg.get("provider") or {}), len(new_auth))
        return dict(self._last_runtime_apply)

    def sync_from_backend(self) -> list[dict]:
        auth = self._load_auth()
        cfg = self._load_config()
        providers_cfg = cfg.get("provider") or {}
        vendors = []
        for pid, val in auth.items():
            api_key = self._extract_key(val)
            if not api_key:
                continue
            pcfg = providers_cfg.get(pid) or {}
            opts = pcfg.get("options") or {}
            base = opts.get("baseURL") or opts.get("baseUrl") or ""
            models = list((pcfg.get("models") or {}).keys())
            vendors.append({
                "name": pcfg.get("name") or pid.replace("-", " ").title(),
                "provider": pid,
                "api_url": base,
                "endpoint_type": "anthropic" if "anthropic" in (pcfg.get("npm") or "") else "openai",
                "keys": [{
                    "name": f"from {self.name}",
                    "api_key": api_key,
                    "models": models,
                }],
            })
        return vendors

    def get_status(self) -> dict:
        from backends.base import detect_install, status_from_detect

        # OpenCode is primarily a CLI (TUI); config dirs support install evidence
        det = detect_install(
            cli_commands=("opencode", "opencode.exe"),
            process_markers=("opencode", "opencode.exe"),
            data_dirs=[self._auth_path.parent],
            config_files=[self._auth_path, self._config_path],
            treat_config_as_installed=True,
        )
        auth = self._load_auth()
        n_auth = sum(1 for v in auth.values() if self._extract_key(v))
        try:
            cfg = self._load_config()
            n_prov = len(cfg.get("provider") or {})
        except Exception:
            n_prov = 0
        msg = f"{n_auth} credential(s), {n_prov} provider(s) in config"
        return status_from_detect(
            det,
            not_installed_message="opencode CLI not found",
            message=msg,
        )

    def get_version(self) -> str:
        try:
            r = subprocess.run(
                ["opencode", "--version"],
                capture_output=True, text=True, timeout=5,
            )
            return (r.stdout + r.stderr).strip().split("\n")[0][:60]
        except Exception:
            return ""

    def get_config_template(self) -> list[dict]:
        return [
            {"key": "auth_path", "label": "Auth File", "type": "text",
             "default": str(self._auth_path), "help": "Path to auth.json"},
            {"key": "config_path", "label": "Config File", "type": "text",
             "default": str(self._config_path), "help": "opencode.jsonc provider definitions"},
        ]

    @property
    def config_files(self) -> list[dict]:
        return [
            {"path": str(self._config_path), "label": "Global Config", "type": "jsonc"},
            {"path": str(self._tui_config_path), "label": "TUI Config", "type": "jsonc"},
            {"path": str(self._auth_path), "label": "Auth File", "type": "json"},
        ]
